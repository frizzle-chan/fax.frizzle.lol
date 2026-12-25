"""
A real image of the bot, a fake Discord and a fake receipt printer.

Nothing is known about the inside of the image: it gets the environment
variables it has in production, people write to it on Discord, and what counts is
the paper that comes out. Run it with e2e/run <image>; see README.md.
"""
import contextlib
import itertools
import json
import os
import re
import urllib.request
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Any, Callable, Iterator, List, Optional

import escpos_stream
import page as paper
import pytest
from container import (GATE_IMAGE, Container, ContainerError, Harness, Publish,
                       Sandbox, bind_host)
from fake_discord import FakeDiscord, File
from PIL import Image, ImageDraw
from trust_store import ChainServer, trusted
from verify_live import PRINT_CODE

HERE = Path(__file__).parent
IMAGE = os.environ['E2E_IMAGE']
BASELINE = os.environ.get('E2E_BASELINE')
PLATFORM = os.environ.get('E2E_PLATFORM')  # say linux/amd64, if the runtime can emulate it
EXPECT_SHA = os.environ.get('E2E_EXPECT_SHA')
HEALTH_PORT = 8080

# Everything happens in this one minute, so that a page can be compared to the
# last pixel. In Chicago it is still Christmas Eve, 8:30PM.
MOMENT = datetime(2026, 12, 25, 2, 30, tzinfo=timezone.utc)
# The last line needs more than the font: Pillow must find libfribidi to join the
# family and the Arabic letters, and to write Hebrew and Arabic from the right.
FAX_TEXT = ('Hello printer!\nemoji 😊 👀 😂 🌚 and 日本語 テスト ünï\n'
            '👨\u200d👩\u200d👧 שלום عربي')

Obj = dict[str, Any]


def picture(size: tuple[int, int], fmt: str) -> bytes:
    """Greys, a colour and hard edges, in a black frame."""
    img = Image.linear_gradient('L').point(lambda v: 40 + v // 2).resize(size).convert('RGB')
    draw = ImageDraw.Draw(img)
    w, h = size
    draw.rectangle((w // 8, h // 6, w // 3, h // 2), fill=(0, 0, 0))
    draw.ellipse((w // 2, h // 4, w * 3 // 4, h * 3 // 4), fill=(200, 30, 30))
    draw.rectangle((0, 0, w - 1, h - 1), outline=(0, 0, 0), width=max(4, w // 64))
    stream = BytesIO()
    img.save(stream, fmt)
    return stream.getvalue()


class Printer:
    """Remote control of the fake printer (printer_box.py)."""

    def __init__(self, box: Container) -> None:
        self.box = box

    def _call(self, path: str, method: str = 'GET') -> bytes:
        request = urllib.request.Request(self.box.url(9101, path), method=method)
        with urllib.request.urlopen(request, timeout=10) as reply:
            return reply.read()

    def press(self, button: str) -> None:
        self._call(f'/{button}', 'POST')

    @property
    def job_count(self) -> int:
        return json.loads(self._call('/state'))['jobs']

    @property
    def status_requests(self) -> List[str]:
        return json.loads(self._call('/state'))['status_requests']

    def job(self, number: int) -> bytes:
        return self._call(f'/jobs/{number}')


class Office:
    """The bot with everything around it."""

    def __init__(self, harness: Harness, image: str) -> None:
        self.harness = harness
        self.discord = harness.discord
        scripts = {HERE / name: f'/srv/{name}' for name in ('printer_box.py', 'fake_printer.py')}
        box = harness.sandbox.run(GATE_IMAGE, ['python3', '-u', '/srv/printer_box.py'],
                                  name='printer', mounts=scripts, memory='64m')
        box.wait_log('printer ready')
        self.printer = Printer(box)
        self.alice = self.discord.add_user('alice', avatar=picture((256, 256), 'PNG'))
        self.bob = self.discord.add_user('bob')  # has no avatar
        self.discord.set_app_owner(self.alice)
        guild = self.discord.add_guild('Guild', members=[self.alice, self.bob])
        self.room = self.discord.add_channel(guild, 'general')
        self.bot = harness.run_bot(image, memory='384m', platform=PLATFORM, env={
            'PRINTER_HOST': 'printer',
            'PRINTER_PROFILE': 'TM-T88III',
            'TZ': 'America/Chicago',
            'HEALTH_PORT': str(HEALTH_PORT),
        })
        self.errors_expected = 0
        synced = self.discord.send_dm(self.alice, '$sync')  # registers /fax
        self.discord.wait_for_message(synced['channel_id'], 'Commands synced', after=synced)

    def errors(self) -> int:
        """How many tracebacks the bot has printed."""
        return self.bot.logs().count('Traceback (most recent call last)')

    @contextlib.contextmanager
    def expecting_errors(self) -> Iterator[None]:
        before = self.errors()
        yield
        self.discord.wait_idle(1)  # it may answer first and print the error after
        self.errors_expected += self.errors() - before

    def check_bot_is_well(self) -> None:
        """An error nobody saw on Discord counts too, and so does a late crash."""
        self.bot.assert_running()
        assert self.errors() == self.errors_expected, (
            'the bot printed a traceback that no test asked for; see its output')

    def reactions(self, message: Obj) -> List[str]:
        """The bot's reactions, in the order it added them."""
        [live] = [m for m in self.discord.messages(message['channel_id'])
                  if m['id'] == message['id']]
        return [r['emoji']['name'] for r in live.get('reactions', []) if r['me']]

    def wait_for_reaction(self, message: Obj, emoji: str) -> None:
        def answered() -> bool:
            seen = self.reactions(message)
            assert emoji in seen or not {'✅', '❌'} & set(seen), (
                f'the bot reacted with {seen}, not {emoji}; the end of its output:\n'
                f'{self.bot.logs(tail=15)}')
            return emoji in seen

        self.discord.wait_until(answered, what=f'the reaction {emoji}')

    def print_dm(self, text: str, files: List[File], user: Optional[Obj] = None) -> Image.Image:
        """Send a DM and return the one page it printed."""
        before = self.printer.job_count
        message = self.discord.send_dm(user or self.alice, text, files)
        self.wait_for_reaction(message, '✅')
        return self.only_page_since(before)

    def only_page_since(self, before: int) -> Image.Image:
        self.discord.wait_until(lambda: self.printer.job_count > before, what='a print job')
        self.discord.wait_idle(1)  # time for a second one, if there is a bug
        assert self.printer.job_count == before + 1, 'printed more than that one fax'
        return read_page(self.printer.job(before))


def read_page(data: bytes) -> Image.Image:
    """Check that the bytes are one complete, sane print job; returns the page."""
    job = escpos_stream.parse(data)
    assert job.unparsed == b'', f'not ESC/POS we know: {job.unparsed[:40]!r}'
    assert job.image is not None, 'no picture in the print job'
    assert all(f.width == 512 for f in job.fragments), 'the paper is 512 dots wide'
    assert job.ink_pixels > 500, 'a blank page'
    assert job.fed and job.cut, 'the paper was not fed and cut'
    return job.image


def discord_at(moment: datetime) -> FakeDiscord:
    """A Discord whose ids, and so the times of its messages, start at `moment`."""
    discord = FakeDiscord()
    ids = itertools.count((int(moment.timestamp() * 1000) - 1_420_070_400_000) << 22)
    discord._snowflake = lambda: str(next(ids))  # type: ignore[method-assign]
    return discord


def pull(harness: Harness, image: str) -> None:
    """Get what the registry has now: a tag like `main` may be old on this machine."""
    registry, slash, _ = image.partition('/')
    if slash and re.search('[.:]', registry) and '@' not in image:
        platform = ['--platform', PLATFORM] if PLATFORM else []
        harness.sandbox.runtime('pull', *platform, image, timeout=900)


def open_office(image: str) -> Iterator[Office]:
    publish = [Publish(HEALTH_PORT), Publish(9101, 'printer')]
    with Harness(publish=publish, discord=discord_at(MOMENT)) as harness:
        if not os.environ.get('E2E_NO_PULL'):
            pull(harness, image)
        office = Office(harness, image)
        yield office
        office.check_bot_is_well()
        harness.discord.assert_clean()


@pytest.fixture(scope='module')
def office(note: Callable[[str], None]) -> Iterator[Office]:
    offices = open_office(IMAGE)
    office = next(offices)
    note(f'tested {IMAGE}, which is {image_id(office, IMAGE)}')
    yield office
    next(offices, None)  # its last checks


def full_fax(office: Office) -> Image.Image:
    return office.print_dm(FAX_TEXT, [File('a.png', picture((512, 256), 'PNG')),
                                      File('b.jpg', picture((1024, 700), 'JPEG'))])


@pytest.fixture(scope='module')
def fax(office: Office) -> Image.Image:
    """The printed page of one DM with everything in it."""
    image = full_fax(office)
    if folder := os.environ.get('E2E_ARTIFACTS'):
        Path(folder).mkdir(parents=True, exist_ok=True)
        image.save(Path(folder) / 'page.png')
    if os.environ.get('E2E_UPDATE_GOLDEN'):
        paper.save_golden(image, IMAGE, image_id(office, IMAGE))
    return image


def image_id(office: Office, image: str) -> str:
    found = office.harness.sandbox.runtime('image', 'inspect', '--format', '{{.Id}}', image)
    return 'sha256:' + found.removeprefix('sha256:')


def golden_part(name: str) -> Image.Image:
    return paper.parts(Image.open(paper.GOLDEN))[name]


def test_dm_prints_one_page_and_answers_with_a_preview(office: Office, fax: Image.Image) -> None:
    assert fax.height > 960  # long enough for python-escpos to send it in pieces
    messages = office.discord.dm_messages(office.alice)
    sent = next(m for m in messages if m['content'] == FAX_TEXT)
    assert office.reactions(sent) == ['🖨', '✅']

    office.discord.wait_until(lambda: any(m['attachments'] and int(m['id']) > int(sent['id'])
                                          for m in office.discord.messages(sent['channel_id'])),
                              what='the preview, a message with fax.png')
    preview = office.discord.wait_for_message(sent['channel_id'], after=sent,
                                              where=lambda m: bool(m['attachments']))
    [attached] = preview['attachments']
    assert attached['filename'] == 'fax.png'
    image = Image.open(BytesIO(office.discord.attachment_bytes(attached)))
    assert image.format == 'PNG' and image.size == (fax.width + 16, fax.height)
    # Same words as on paper. (Greys may be dithered differently, and there is a
    # "Sent to printer" badge in the corner.)
    top, bottom = paper.split(fax)[1][0], paper.split(fax)[3][1]
    words = (0, top, fax.width, bottom)
    shown = image.crop((8, 0, 8 + fax.width, fax.height)).crop(words)
    assert paper.pixels_apart(shown, fax.crop(words)) == 0


def test_text_is_printed_in_unifontex(fax: Image.Image) -> None:
    """Emoji, Japanese, Hebrew and Arabic included: another font has other shapes, or
    boxes, and without libfribidi the last line is backwards."""
    printed, expected = paper.parts(fax)['text'], golden_part('text')
    assert printed.size == expected.size, 'other font or line breaks'
    assert paper.pixels_apart(printed, expected) == 0


def test_timestamp_is_in_the_configured_time_zone(fax: Image.Image) -> None:
    """02:30 UTC on the 25th must read 'Thu, Dec 24th, 2026 8:30PM'."""
    printed, expected = paper.parts(fax)['timestamp'], golden_part('timestamp')
    assert printed.size == expected.size and paper.pixels_apart(printed, expected) == 0, (
        "not 'Thu, Dec 24th, 2026 8:30PM': is TZ ignored, or its data missing?")


def test_page_looks_like_the_golden_one(fax: Image.Image, note: Callable[[str], None]) -> None:
    about = json.loads(paper.GOLDEN.with_suffix('.json').read_text())
    summary, wrong = paper.compare(fax, Image.open(paper.GOLDEN))
    note(f"page vs golden ({about['printed_by']}): {summary}")
    assert not wrong, '; '.join(wrong)


def test_fax_command_prints_the_same_as_a_dm(office: Office) -> None:
    text = 'the quick brown fox jumps over the lazy dog'
    by_dm = office.print_dm(text, [])
    before = office.printer.job_count
    reply = office.discord.send_slash_command('fax', {'text': text}, user=office.alice,
                                              channel=office.room)
    assert reply.ephemeral and 'Fax sent' in reply.content
    by_command = office.only_page_since(before)
    assert by_command.size == by_dm.size
    assert paper.pixels_apart(by_command, by_dm) == 0


def test_user_without_avatar(office: Office) -> None:
    page = office.print_dm('hi', [], user=office.bob)
    assert len(paper.split(page)) >= 4  # stand-in avatar, name, time, text


def test_messages_in_a_guild_are_ignored(office: Office) -> None:
    before = office.printer.job_count
    public = office.discord.send_message(office.bob, office.room, 'not a fax')
    # The bot handles messages in order: when this one is on paper, it has long
    # decided about the other.
    office.print_dm('a fax', [], user=office.bob)
    assert office.printer.job_count == before + 1
    assert office.reactions(public) == []
    assert not [m for m in office.discord.messages(office.room)
                if m['author']['id'] == office.discord.bot['id']]


def test_faxes_sent_at_once_come_out_one_by_one(office: Office) -> None:
    before = office.printer.job_count
    sent = [office.discord.send_dm(office.bob, f'number {n}') for n in range(3)]
    for message in sent:
        office.wait_for_reaction(message, '✅')
    office.discord.wait_until(lambda: office.printer.job_count >= before + 3)
    pages = {read_page(office.printer.job(before + n)).tobytes() for n in range(3)}
    assert len(pages) == 3 and office.printer.job_count == before + 3


def test_printer_offline_then_back(office: Office) -> None:
    before = office.printer.job_count
    office.printer.press('off')
    try:
        with office.expecting_errors():
            lost = office.discord.send_dm(office.bob, 'nobody home')
            office.wait_for_reaction(lost, '❌')
            assert office.reactions(lost) == ['🖨', '❌']
            reply = office.discord.send_slash_command('fax', {'text': 'nobody home'},
                                                      user=office.alice, channel=office.room)
            assert reply.ephemeral and 'Fax failed' in reply.content
    finally:
        office.printer.press('on')
    office.discord.wait_idle(1)
    assert not [m for m in office.discord.messages(lost['channel_id'])
                if m['attachments'] and int(m['id']) > int(lost['id'])], 'sent a preview'
    office.bot.assert_running()
    office.print_dm('back again', [], user=office.bob)
    assert office.printer.job_count == before + 1


def test_prints_after_discord_hangs_up(office: Office) -> None:
    logins = office.discord.identifies + office.discord.resumes
    with office.expecting_errors():  # discord.py may log one
        office.discord.drop_connection()
        office.discord.wait_until(
            lambda: office.discord.identifies + office.discord.resumes > logins,
            timeout=60, what='bot to reconnect')
    office.print_dm('still here', [], user=office.bob)


def test_trusts_the_real_discord(office: Office) -> None:
    """With its own root certificates, which all other tests replace: trust_store.py."""
    with ChainServer(bind_host()) as server, \
            Sandbox(discord_port=server.port, ca=office.harness.ca) as sandbox:
        # Like sandbox.run(), but without its SSL_CERT_FILE and friends.
        bot = Container(sandbox, f'{sandbox.id}-app', 'app')
        sandbox._containers.append(bot)
        sandbox.runtime('create', '--name', bot.name, '--label', 'e2e-harness=1',
                        '--network', sandbox.id, '--memory', '384m', *sandbox._no_proxy(),
                        *(['--platform', PLATFORM] if PLATFORM else []),
                        '-e', f'DISCORD_TOKEN={office.discord.token}', '-e', 'PRINTER_HOST=printer',
                        '-e', 'PRINTER_PROFILE=TM-T88III', IMAGE)
        sandbox._check_networks(bot)
        sandbox.runtime('start', bot.name)
        office.discord.wait_until(lambda: trusted(bot.logs()) is not None or not bot.running,
                                  timeout=60, what='the bot to judge the real certificate')
        verdict, output = trusted(bot.logs()), bot.logs(tail=15)
    assert verdict is not False, (
        'the image has no root certificate for the real discord.com (ca-certificates missing?)')
    assert verdict, f'cannot tell if the image trusts the real discord.com:\n{output}'


def test_healthz(office: Office, note: Callable[[str], None]) -> None:
    jobs = office.printer.job_count
    health = json.loads(office.bot.wait_http(HEALTH_PORT, '/healthz'))
    assert health['status'] == 'ok'
    assert {name: check['ok'] for name, check in health['checks'].items()} == {
        'discord': True, 'printer': True}
    unchecked = '' if EXPECT_SHA else ' (not checked: no --expect-sha given)'
    note(f"/healthz says commit {health['commit']}{unchecked}")
    if EXPECT_SHA:
        assert health['commit'].startswith(EXPECT_SHA), 'the image is of another commit'
    asked = office.printer.status_requests
    for _ in range(20):
        office.bot.wait_http(HEALTH_PORT, '/healthz')
    assert office.printer.status_requests == asked, 'asks the printer every time'
    # Nothing but DLE EOT n, which are questions; no paper moved.
    assert asked and all(re.fullmatch('(10040[1-4])+', request) for request in asked)
    assert office.printer.job_count == jobs


def test_receipt_of_verify_live(office: Office) -> None:
    """`e2e/verify-live --print`, before it ever touches real paper."""
    def python(*args: str) -> str:
        return office.harness.sandbox.runtime('exec', office.bot.name, 'python', *args)

    try:
        python('-c', 'pass')
    except ContainerError:
        office.bot.assert_running()
        pytest.skip('the image has no python on its PATH, so --print cannot work')
    before = office.printer.job_count
    python('-c', PRINT_CODE, 'abc1234')
    assert office.printer.job_count == before + 1
    assert office.printer.job(before) == b'\x1b@deploy ok abc1234\n\x1bd\x06\x1dV\x00\x10\x04\x04'


@pytest.mark.skipif(not BASELINE, reason='no --baseline given')
def test_page_looks_like_the_baseline_images(fax: Image.Image, office: Office,
                                             note: Callable[[str], None]) -> None:
    assert BASELINE
    office.harness.sandbox.runtime('pull', BASELINE, timeout=900, check=False)
    if image_id(office, IMAGE) == image_id(office, BASELINE):
        note('page vs baseline: they are the same image, so this only shows that '
             'printing is repeatable')
    offices = open_office(BASELINE)
    try:
        reference = full_fax(next(offices))
    finally:
        offices.close()  # type: ignore[attr-defined]
    summary, wrong = paper.compare(fax, reference)
    note(f'page vs baseline ({BASELINE}): {summary}')
    assert not wrong, '; '.join(wrong)
