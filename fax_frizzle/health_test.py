import asyncio
import socket
from types import SimpleNamespace
from typing import Any, List, Optional, Tuple
from unittest.mock import create_autospec

import aiohttp
import discord
import pytest
from escpos.printer import Network

from fax_frizzle import make_bot
from fax_frizzle.health import (STATUS_REQUESTS, HealthServer, PrinterCheck,
                                check_discord, get_git_commit, read_status)

FINE = b'\x12\x12\x12'


def make_client(ready: bool = True, closed: bool = False, connected: bool = True,
                latency: float = 0.05) -> Any:
    """The gateway side of a discord.Client."""
    client = create_autospec(discord.Client, instance=True, latency=latency)
    client.is_ready.return_value = ready
    client.is_closed.return_value = closed
    client.ws = SimpleNamespace(open=connected) if ready else None
    return client


class Printer:
    """A printer that notes what it is sent; `answer` None means it stays silent."""

    def __init__(self, answer: Optional[bytes] = FINE) -> None:
        self.answer = answer
        self.received: List[bytes] = []

    async def __aenter__(self) -> 'Printer':
        self.server = await asyncio.start_server(self._serve, '127.0.0.1', 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc: object) -> None:
        self.server.close()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        got = await reader.read(100)
        self.received.append(got)
        if self.answer is not None:
            writer.write(self.answer)
            await writer.drain()
        self.received[-1] += await reader.read()  # until the bot hangs up
        writer.close()


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


@pytest.mark.parametrize('client, ok', [
    (make_client(), True),
    (make_client(ready=False), False),
    (make_client(closed=True), False),
    (make_client(connected=False), False),
    (make_client(latency=float('nan')), False),
    (make_client(latency=float('inf')), False),
])
def test_check_discord(client: discord.Client, ok: bool) -> None:
    assert check_discord(client).ok is ok


@pytest.mark.parametrize('answer, ok, detail', [
    (FINE, True, 'online, has paper'),
    (b'\x12\x12\x1e', True, 'online, paper low'),
    (b'\x1a\x32\x72', False, 'out of paper'),
    (b'\x1a\x16\x12', False, 'cover is open'),
    (b'\x1a\x52\x12', False, 'error'),
    (b'\x1a\x12\x12', False, 'offline'),
])
def test_read_status(answer: bytes, ok: bool, detail: str) -> None:
    check = read_status(*answer)
    assert (check.ok, check.detail) == (ok, detail)


def test_printer_is_only_asked_for_its_status_and_not_all_the_time() -> None:
    async def scenario() -> None:
        async with Printer() as printer:
            check = PrinterCheck('127.0.0.1', printer.port, asyncio.Lock(), max_age=0.2)
            answers = await asyncio.gather(*(check() for _ in range(5)))
            assert all(a.ok for a in answers)
            assert (await check()).detail == 'online, has paper'
            assert len(printer.received) == 1
            await asyncio.sleep(0.3)
            await check()
            await asyncio.sleep(0.1)
            assert printer.received == [STATUS_REQUESTS] * 2
    asyncio.run(scenario())


def test_printer_is_left_alone_during_a_print_job() -> None:
    async def scenario() -> None:
        lock = asyncio.Lock()
        async with Printer() as printer:
            check = PrinterCheck('127.0.0.1', printer.port, lock)
            async with lock:
                assert (await check()).detail == 'busy'
            assert printer.received == []
    asyncio.run(scenario())


def test_printer_unreachable() -> None:
    async def scenario() -> None:
        check = PrinterCheck('127.0.0.1', free_port(), asyncio.Lock())
        assert (await check()).ok is False
    asyncio.run(scenario())


def test_printer_that_does_not_answer() -> None:
    async def scenario() -> None:
        async with Printer(answer=None) as printer:
            check = PrinterCheck('127.0.0.1', printer.port, asyncio.Lock(), timeout=0.2)
            assert 'does not tell its status' in (await check()).detail
    asyncio.run(scenario())


def test_healthz(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / '.commit_sha').write_text('abc1234\n')

    async def get(client: discord.Client, answer: bytes) -> Tuple[int, Any]:
        port = free_port()
        async with Printer(answer) as printer:
            check = PrinterCheck('127.0.0.1', printer.port, asyncio.Lock())
            runner = await HealthServer(client, check, port).start()
            assert runner
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(f'http://127.0.0.1:{port}/healthz') as reply:
                        return reply.status, await reply.json()
            finally:
                await runner.cleanup()

    status, body = asyncio.run(get(make_client(), FINE))
    assert status == 200
    assert body['status'] == 'ok' and body['commit'] == 'abc1234'

    status, body = asyncio.run(get(make_client(), b'\x1a\x32\x72'))
    assert status == 503
    assert body['status'] == 'unhealthy'
    assert body['checks']['discord']['ok'] is True
    assert body['checks']['printer'] == {'ok': False, 'detail': 'out of paper'}

    status, body = asyncio.run(get(make_client(ready=False), FINE))
    assert status == 503 and body['checks']['discord']['ok'] is False


@pytest.mark.parametrize('port', ['taken', '99999', 'tcp://192.0.2.1:80'])
def test_bot_starts_without_a_health_endpoint(port: str, monkeypatch: pytest.MonkeyPatch,
                                              capsys: pytest.CaptureFixture[str]) -> None:
    """discord.py gives up on the bot if setup_hook raises."""
    with socket.create_server(('', 0)) as other:
        if port == 'taken':
            port = str(other.getsockname()[1])
        monkeypatch.setenv('HEALTH_PORT', port)
        asyncio.run(make_bot(Network('192.0.2.1')).setup_hook())
    assert f'No health endpoint on port {port}: ' in capsys.readouterr().out


def test_commit_is_unknown_outside_an_image(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    assert get_git_commit() == 'unknown'
