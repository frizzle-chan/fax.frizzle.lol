"""What verify_live.py says about clusters in various states of repair."""
import json
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import pytest
import verify_live

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
OLD, NEW = '20261126024246-f92fe09', '20261225110000-abc1234'
SHA = 'abc1234' + 33 * '0'
DIGEST = 'sha256:' + 64 * 'd'
FAX = '[2026-12-25 05:00:00] Received fax DM from somebody'
RECONNECT = ['[2026-12-25 05:00:00] [ERROR   ] discord.client: Attempting a reconnect in 1.96s',
             'Traceback (most recent call last):', '  File "x.py", line 1, in <module>',
             'aiohttp.client_exceptions.ClientConnectorError: Cannot connect to host']
CRASH = ['Traceback (most recent call last):', '  File "x.py", line 1, in <module>',
         'OSError: [Errno 113] No route to host', '',
         'During handling of the above exception, another exception occurred:', '',
         'Traceback (most recent call last):', '  File "x.py", line 2, in <module>',
         'escpos.exceptions.DeviceNotFoundError: a private message']


def stamp(minutes_ago: float) -> str:
    return (NOW - timedelta(minutes=minutes_ago)).isoformat().replace('+00:00', 'Z')


class Cluster:
    """Answers kubectl; the attributes are what a test can break."""

    def __init__(self) -> None:
        self.time = NOW
        self.tag = self.newest = NEW
        self.generation = 5
        self.pods = 1
        self.age = 30.0
        self.state: Dict[str, Any] = {}
        self.digest = DIGEST
        self.log = ['[...] discord.gateway: Shard ID None has connected to Gateway (Session ...).',
                    'Logged in as fax#1234']
        self.commands: List[tuple[str, ...]] = []
        self.on_sleep: Callable[[], None] = lambda: None
        self.health: Optional[Dict[str, Any]] = None
        self.serve_health()

    def sleep(self, seconds: float) -> None:
        self.time += timedelta(seconds=seconds)
        self.on_sleep()

    def serve_health(self, commit: str = SHA, printer: str = 'online, has paper') -> None:
        ok = printer.startswith('online')
        self.health = {'status': 'ok' if ok else 'unhealthy', 'commit': commit, 'checks': {
            'discord': {'ok': True, 'detail': 'connected'}, 'printer': {'ok': ok, 'detail': printer}}}

    def pod(self) -> Dict[str, Any]:
        state = {'ready': True, 'restartCount': 0, 'imageID': f'ghcr.io/x/fax@{self.digest}',
                 'state': {'running': {'startedAt': stamp(self.age)}}} | self.state
        return {'metadata': {'name': 'fax-1', 'labels': {'app': 'fax'}},
                'spec': {'nodeName': 'node', 'containers': [{'image': f'ghcr.io/x/fax:{self.tag}'}]},
                'status': {'startTime': stamp(self.age), 'containerStatuses': [state]}}

    def kubectl(self, *args: str) -> str:
        self.commands.append(args)
        if args[0] == 'logs':
            return '\n'.join(f'{stamp(self.age)} {line}' for line in self.log)
        assert args[0] == 'get', f'not a read: {args}'
        ready = {'conditions': [{'type': 'Ready', 'status': 'True'}]}
        container = {'image': f'ghcr.io/x/fax:{self.tag}@{DIGEST}'}
        return json.dumps({
            'deployment': {
                'metadata': {'generation': 5},
                'spec': {'template': {'spec': {'containers': [container]}}},
                'status': {'observedGeneration': self.generation, 'replicas': 1,
                           'updatedReplicas': 1, 'readyReplicas': 1}},
            'pods': {'items': [self.pod()] * self.pods},
            'imagepolicy': {'metadata': {'name': 'fax'},
                            'status': ready | {'latestRef': {'tag': self.newest}}},
            'kustomization': {'metadata': {'name': args[2]}, 'spec': {'suspend': True},
                              'status': ready},
        }.get(args[1], {'metadata': {'name': args[2]}, 'status': ready}))


@pytest.fixture
def cluster(monkeypatch: pytest.MonkeyPatch) -> Cluster:
    fake = Cluster()
    monkeypatch.setattr(verify_live, 'find_kubectl', lambda: None)
    monkeypatch.setattr(verify_live, 'kubectl', fake.kubectl)
    monkeypatch.setattr(verify_live, 'read_health', lambda pod, port: fake.health)
    monkeypatch.setattr(verify_live, 'now', lambda: fake.time)
    monkeypatch.setattr(verify_live.time, 'sleep', fake.sleep)
    return fake


def verdict(capsys: pytest.CaptureFixture[str], *args: str) -> str:
    code = verify_live.main(list(args))
    out = capsys.readouterr().out
    assert (code == 0) is out.endswith('PASS\n')
    assert 'somebody' not in out and 'private' not in out, 'showed a log line'
    return out.splitlines()[-1]


def test_healthy(cluster: Cluster, capsys: pytest.CaptureFixture[str]) -> None:
    assert verdict(capsys, '--expect-sha', SHA) == 'PASS'


def test_waits_until_flux_has_rolled_it_out(cluster: Cluster,
                                            capsys: pytest.CaptureFixture[str]) -> None:
    cluster.tag = cluster.newest = OLD

    def progress() -> None:
        if cluster.time > NOW + timedelta(minutes=5):
            cluster.newest = NEW
        if cluster.time > NOW + timedelta(minutes=8):
            cluster.tag = NEW

    cluster.on_sleep = progress
    assert verdict(capsys, '--expect-sha', SHA) == 'PASS'
    assert cluster.time > NOW + timedelta(minutes=8)


def broken(change: Callable[[Cluster], object], reason: str) -> Any:
    return pytest.param(change, reason, id=reason)


@pytest.mark.parametrize('change, reason', [
    broken(lambda c: c.__dict__.update(tag=OLD, newest=OLD), 'found no image of abc1234'),
    broken(lambda c: c.__dict__.update(tag=OLD), 'apps is suspended'),
    broken(lambda c: c.__dict__.update(generation=4), 'rollout of .* not complete'),
    broken(lambda c: c.__dict__.update(pods=2), '2 pods'),
    broken(lambda c: c.__dict__.update(digest='sha256:other'), 'the pod runs'),
    broken(lambda c: c.state.update(restartCount=3), 'restarted 3 times'),
    broken(lambda c: c.state.update(ready=False), 'not ready'),
    broken(lambda c: c.state.update(state={'waiting': {'reason': 'CrashLoopBackOff'}}),
           'keeps crashing'),
    broken(lambda c: c.state.update(state={'waiting': {'reason': 'ImagePullBackOff'}}),
           'waiting: ImagePullBackOff'),
    broken(lambda c: c.log.clear(), 'has not connected to Discord'),
    broken(lambda c: c.log.extend(RECONNECT), 'lost its connection to Discord'),
    broken(lambda c: c.log.extend([FAX, *CRASH]), 'DeviceNotFoundError .* no fax has worked since'),
    broken(lambda c: c.serve_health(printer='out of paper'), 'printer: out of paper'),
    broken(lambda c: c.serve_health(commit='unknown'), "commit 'unknown'"),
    broken(lambda c: c.__dict__.update(health={'status': 'ok', 'commit': SHA, 'checks': {}}),
           'does not check discord and printer'),
])
def test_says_what_is_wrong(change: Callable[[Cluster], object], reason: str, cluster: Cluster,
                            capsys: pytest.CaptureFixture[str]) -> None:
    change(cluster)
    last = verdict(capsys, '--expect-sha', SHA, '--wait', '1')
    assert last.startswith('FAIL')
    assert re.search(reason, last), last


def test_a_new_pod_must_stay_up(cluster: Cluster, capsys: pytest.CaptureFixture[str]) -> None:
    cluster.age = 0.1
    assert 'only just started' in verdict(capsys)
    assert verdict(capsys, '--wait', '2') == 'PASS'


def test_past_trouble_is_forgiven(cluster: Cluster, capsys: pytest.CaptureFixture[str]) -> None:
    cluster.log += [*CRASH, FAX, *RECONNECT, 'discord.gateway: has successfully RESUMED session']
    assert verdict(capsys) == 'PASS'


def test_a_slow_print_is_not_an_outage(cluster: Cluster,
                                       capsys: pytest.CaptureFixture[str]) -> None:
    cluster.log.append('[...] discord.gateway: Shard ID None heartbeat blocked for more than 10 s.')
    assert verdict(capsys) == 'PASS'


def test_healthz_is_required_if_the_deployed_commit_has_it(
        cluster: Cluster, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    def git(*args: str) -> str:
        identity = ['-c', 'user.name=x', '-c', 'user.email=x', '-c', 'commit.gpgsign=false']
        return subprocess.run(['git', *identity, *args], cwd=tmp_path, check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit() -> str:
        git('commit', '--allow-empty', '-m', 'x')
        return git('rev-parse', 'HEAD')[:7]

    git('init')
    before = commit()
    (tmp_path / 'fax_frizzle').mkdir()
    (tmp_path / 'fax_frizzle' / 'health.py').touch()
    git('add', '.')
    after = commit()
    monkeypatch.setattr(verify_live, 'HERE', tmp_path)
    cluster.health = None
    for sha, required in ((before, False), (after, True), ('abc1234', True)):
        cluster.tag = cluster.newest = f'20261225110000-{sha}'
        for args in ([], ['--expect-sha', sha, '--wait', '0']):
            assert (f'{sha} should have /healthz' in verdict(capsys, *args)) is required


def test_without_a_sha_the_newest_image_must_run(cluster: Cluster,
                                                 capsys: pytest.CaptureFixture[str]) -> None:
    assert verdict(capsys) == 'PASS'
    cluster.tag = OLD
    assert 'Flux knows of' in verdict(capsys)


@pytest.mark.parametrize('stderr, code', [
    ('Unable to connect to the server: dial tcp 192.0.2.1:6443: i/o timeout', 2),
    ('error: You must be logged in to the server (Unauthorized)', 2),
    ('Error from server (NotFound): deployments.apps "fax" not found', 1),
])
def test_no_answer_is_not_a_verdict(stderr: str, code: int, tmp_path: Path,
                                    monkeypatch: pytest.MonkeyPatch,
                                    capsys: pytest.CaptureFixture[str]) -> None:
    """With a real process for once, instead of a patched kubectl()."""
    stub = tmp_path / 'kubectl'
    stub.write_text(f"#!/bin/sh\n[ $1 = version ] || {{ echo '{stderr}' >&2; exit 1; }}\n")
    stub.chmod(0o755)
    monkeypatch.setattr(verify_live, 'KUBECTL', str(stub))
    assert verify_live.main(['--wait', '0']) == code
    assert stderr.rpartition(': ')[2] in capsys.readouterr().out
