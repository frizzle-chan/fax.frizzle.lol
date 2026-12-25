"""
Is the bot that Flux deployed to the k3s cluster working? See README.md.

Only reads: `kubectl get`, `logs`, and `port-forward` to the bot's own /healthz.
The one exception is --print, which prints a small receipt from inside the pod.
Log lines can hold people's names and messages, so none are ever shown.
"""
import argparse
import http.client
import json
import os
import re
import selectors
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

HERE = Path(__file__).resolve().parent
NAMESPACE = 'fax'
APP = 'fax'  # the name of the Deployment, its container and the Flux image objects
SETTLE = timedelta(seconds=90)  # how long a new pod must have stayed up; Discord wants a
# sign of life every 41 s, so a bot that cannot give one is gone by then
LOGIN_GRACE = timedelta(seconds=90)  # how long it may take to get onto Discord
RECENT = timedelta(hours=1)

# Runs inside the pod with nothing but the standard library. Prints one line of
# text, feeds, cuts, and asks for the paper status to see that it got through.
PRINT_CODE = r"""
import os, socket, sys
where = os.environ['PRINTER_HOST'], int(os.environ.get('PRINTER_PORT') or 9100)
with socket.create_connection(where, 5) as printer:
    text = 'deploy ok ' + sys.argv[1]
    printer.sendall(b'\x1b@' + text.encode() + b'\n\x1bd\x06\x1dV\x00')
    printer.sendall(b'\x10\x04\x04')
    printer.settimeout(10)
    try:
        paper = printer.recv(1)
    except OSError:
        paper = b''
sys.exit('out of paper' if paper and paper[0] & 0x60 else 0)
"""

Obj = Dict[str, Any]


class Failed(Exception):
    """The deployment is not fine; the message says why."""


class NotYet(Failed):
    """Not fine now, but waiting may help."""


class Unreachable(NotYet):
    """No word from the cluster, so nothing is known about the bot."""


class Unusable(Exception):
    """The check itself cannot run."""


# ------------------------------------------------------------------- kubectl

KUBECTL = os.environ.get('KUBECTL', 'kubectl')


def find_kubectl() -> None:
    try:
        subprocess.run([KUBECTL, 'version', '--client'], check=True, capture_output=True)
    except (OSError, subprocess.CalledProcessError):
        raise Unusable(f'{KUBECTL!r} does not run here; see "After a deploy" in '
                       'e2e/README.md') from None


def kubectl(*args: str) -> str:
    what = f'kubectl {" ".join(args[:4])}'
    try:
        done = subprocess.run([KUBECTL, '--request-timeout=20s', *args],
                              capture_output=True, text=True, errors='replace', timeout=60)
    except subprocess.TimeoutExpired:
        raise Unreachable(f'{what}: no answer within a minute') from None
    if done.returncode != 0:
        reason = (done.stderr.strip().splitlines() or ['no reason given'])[-1]
        known = re.search(r'\(NotFound\)|\(BadRequest\)|command terminated', done.stderr)
        raise (NotYet if known else Unreachable)(f'{what}: {reason}')
    return done.stdout


def get(kind: str, name: str = '', namespace: str = NAMESPACE) -> Obj:
    return json.loads(kubectl('get', kind, *([name] if name else []), '-n', namespace,
                              '-o', 'json'))


# ------------------------------------------------------------------- rollout

def now() -> datetime:
    return datetime.now(timezone.utc)


def parse_time(text: str) -> datetime:
    return datetime.fromisoformat(re.sub(r'(\.\d{6})\d*', r'\1', text)).astimezone(timezone.utc)


def flux_troubles() -> str:
    """What Flux says is wrong along the way from the registry to the cluster."""
    troubles = []
    for kind, name in (('imagerepository', APP), ('imagepolicy', APP),
                       ('imageupdateautomation', ''), ('gitrepository', 'flux-system'),
                       ('kustomization', 'image-automation'), ('kustomization', 'apps')):
        try:
            found = get(kind, name, 'flux-system')
        except NotYet as e:
            troubles.append(str(e))
            continue
        for item in found.get('items', [found]):
            label = f'{kind} {item["metadata"]["name"]}'
            if item.get('spec', {}).get('suspend'):
                troubles.append(f'{label} is suspended')
            for condition in item.get('status', {}).get('conditions', []):
                if condition['type'] == 'Ready' and condition['status'] != 'True':
                    troubles.append(f'{label}: {condition.get("message", "not ready")}')
    return '; Flux: ' + '; '.join(troubles) if troubles else ''


def tag_of(image: str) -> str:
    return image.partition('@')[0].rpartition(':')[2]


def check_rollout(sha: Optional[str]) -> Obj:
    """The running pod, if it is the only one and runs the wanted image."""
    deployment = get('deployment', APP)
    [container] = deployment['spec']['template']['spec']['containers']
    tag = tag_of(container['image'])
    newest = get('imagepolicy', APP, 'flux-system')['status'].get('latestRef', {}).get('tag', '?')
    if sha and not tag.endswith(f'-{sha[:7]}'):
        if newest.endswith(f'-{sha[:7]}'):
            raise NotYet(f'Flux found the image {newest}, but {tag} is still deployed'
                         f'{flux_troubles()}')
        raise NotYet(f'Flux has found no image of {sha[:7]}; its newest is {newest}. Is the '
                     'CI build of that commit done, and did it push an image?' + flux_troubles())
    if not sha and tag != newest:
        raise NotYet(f'{tag} is deployed, but Flux knows of {newest}' + flux_troubles())

    status = deployment['status']
    pods = [p for p in get('pods')['items'] if p['metadata']['labels'].get('app') == APP]
    for pod in pods:
        for state in pod['status'].get('containerStatuses', []):
            waiting = state['state'].get('waiting', {}).get('reason')
            if waiting == 'CrashLoopBackOff':
                last = state.get('lastState', {}).get('terminated', {})
                raise Failed(f'the container keeps crashing: {last.get("reason", "?")}, '
                             f'exit code {last.get("exitCode", "?")}')
            if waiting:
                raise NotYet(f'the container is waiting: {waiting}')
    if status.get('observedGeneration') != deployment['metadata']['generation'] or any(
            status.get(count) != 1 for count in ('replicas', 'updatedReplicas', 'readyReplicas')):
        raise NotYet(f'the rollout of {tag} is not complete')
    if len(pods) != 1:
        raise NotYet(f'{len(pods)} pods exist instead of one')
    pod = pods[0]
    [state] = pod['status']['containerStatuses']
    if 'deletionTimestamp' in pod['metadata'] or not state.get('ready'):
        raise NotYet('the pod is not ready, or is being deleted')

    digest = container['image'].partition('@')[2]
    if digest and not state['imageID'].endswith(digest):
        raise Failed(f'the pod runs {state["imageID"]}, not {digest}')
    started = parse_time(state['state']['running']['startedAt'])
    if state['restartCount'] and now() - started < RECENT:
        last = state.get('lastState', {}).get('terminated', {})
        raise Failed(f'the container has restarted {state["restartCount"]} times, last at '
                     f'{started:%H:%M} UTC: {last.get("reason", "?")}, '
                     f'exit code {last.get("exitCode", "?")}')
    if now() - started < SETTLE:
        raise NotYet('the pod has only just started')
    return pod


# ----------------------------------------------------------------- its output

class Log:
    """What the bot's output says, without repeating any of it."""

    def __init__(self, text: str) -> None:
        self.online = False
        self.gateway_at: Optional[datetime] = None
        self.faxes = 0
        self.errors: List[str] = []  # since the last fax that worked
        self.error_at: Optional[datetime] = None
        previous, in_traceback, reconnecting = '', False, False
        for raw in text.splitlines():
            stamp, _, line = raw.partition(' ')
            if re.search(r'has connected to Gateway|successfully RESUMED|^Logged in as ', line):
                self.online, self.gateway_at = True, parse_time(stamp)
            elif re.search(r'Attempting a reconnect|WebSocket closed with', line):
                self.online, self.gateway_at = False, parse_time(stamp)
            elif re.match(r'\[.{19}\] Received fax (DM|command) from ', line):
                self.faxes += 1
                self.errors = []
            elif line.startswith('Traceback (most recent call last)'):
                if not re.match(r'During handling of|The above exception', previous):
                    # discord.py logs a traceback for every hiccup of the network
                    reconnecting = 'Attempting a reconnect' in previous
                in_traceback = True
            elif in_traceback and re.match(r'\S', line):
                in_traceback = False
                if not reconnecting:
                    kind = re.match(r'[\w.]+', line)
                    self.errors.append(kind[0].rpartition('.')[2] if kind else 'an error')
                    self.error_at = parse_time(stamp)
            if line.strip():
                previous = line


def check_log(pod: Obj) -> Log:
    started = parse_time(pod['status']['containerStatuses'][0]['state']['running']['startedAt'])
    log = Log(kubectl('logs', pod['metadata']['name'], '-n', NAMESPACE, '--timestamps',
                      '--tail=-1'))
    if not log.online:
        why = 'lost its connection to Discord' if log.gateway_at else 'has not connected to Discord'
        kind = NotYet if now() - started < LOGIN_GRACE or log.gateway_at else Failed
        raise kind(f'the bot {why}' + (f' ({log.errors[-1]})' if log.errors else ''))
    if log.errors and log.error_at and now() - log.error_at < RECENT:
        raise Failed(f'{log.errors[-1]} at {log.error_at:%H:%M} UTC, and no fax has worked since')
    return log


# ------------------------------------------------------------------- /healthz

def read_health(pod_name: str, port: int) -> Optional[Obj]:
    """GET /healthz through a port-forward, which needs nothing inside the image.

    None if nothing listens on that port.
    """
    forward = subprocess.Popen(
        [KUBECTL, 'port-forward', '-n', NAMESPACE, f'pod/{pod_name}', f':{port}'],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    try:
        assert forward.stdout
        with selectors.DefaultSelector() as output:
            output.register(forward.stdout, selectors.EVENT_READ)
            line = forward.stdout.readline() if output.select(30) else ''
        ready = re.search(r'127\.0\.0\.1:(\d+)', line)
        if not ready:
            raise NotYet('kubectl port-forward to the pod failed')
        try:
            with urllib.request.urlopen(f'http://127.0.0.1:{ready[1]}/healthz', timeout=15) as r:
                body = r.read()
        except urllib.error.HTTPError as e:
            body = e.read()
        return json.loads(body)
    except (http.client.RemoteDisconnected, ConnectionResetError):
        return None
    except (OSError, ValueError) as e:
        raise NotYet(f'/healthz does not answer: {type(e).__name__}') from None
    finally:
        forward.terminate()
        forward.wait()


def has_healthz(commit: str) -> bool:
    """Whether that commit serves /healthz; if git can't tell, it should."""
    try:
        found = subprocess.run(['git', 'ls-tree', '--full-tree', '--name-only', commit,
                                'fax_frizzle/health.py'], cwd=HERE, capture_output=True)
    except OSError:
        return True
    return found.returncode != 0 or bool(found.stdout)


def check_health(pod: Obj, port: int, sha: str) -> Optional[Obj]:
    health = read_health(pod['metadata']['name'], port)
    if health is None:
        return None
    if not str(health.get('commit', '')).startswith(sha[:7]):
        raise Failed(f'/healthz says commit {health.get("commit")!r}, not {sha[:7]}')
    if missing := {'discord', 'printer'} - set(health['checks']):
        raise Failed(f'/healthz does not check {" and ".join(sorted(missing))}')
    bad = [f'{name}: {c["detail"]}' for name, c in health['checks'].items() if not c['ok']]
    if bad or health['status'] != 'ok':
        raise NotYet('/healthz says ' + (', '.join(bad) or health['status']))
    return health


# ----------------------------------------------------------------------- main

def say(text: str) -> None:
    print(text, flush=True)


def print_receipt(pod: Obj, sha: str) -> None:
    where = ['exec', pod['metadata']['name'], '-n', NAMESPACE, '--']
    for python in ('python', 'python3'):
        try:
            kubectl(*where, python, '-c', 'pass')
        except NotYet:
            continue
        kubectl(*where, python, '-c', PRINT_CODE, sha[:7])
        return
    raise Failed('cannot print a receipt: the image has no python on its PATH')


def verify(sha: Optional[str], minutes: float, health_port: int, receipt: bool) -> None:
    """Raises Failed with the reason if anything is wrong."""
    deadline = now() + timedelta(minutes=minutes)
    said = ''
    while True:
        try:
            pod = check_rollout(sha)
            image = pod['spec']['containers'][0]['image']
            running = tag_of(image).rpartition('-')[2]
            log = check_log(pod)
            health = check_health(pod, health_port, running)
            if not health and has_healthz(running):
                raise NotYet(f'nothing answers on port {health_port}, but {running} should '
                             'have /healthz')
            break
        except NotYet as e:
            if now() > deadline:
                waited = f' (after waiting {minutes:g} min)' if minutes else ''
                if isinstance(e, Unreachable):
                    raise Unusable(f'{e}{waited}') from None
                raise Failed(f'{e}{waited}') from None
            if str(e) != said:
                said = str(e)
                say(f'...   {now():%H:%M:%S} UTC: {said}')
            time.sleep(10)

    say(f'ok    {tag_of(image)} is what runs, in one pod, on {pod["spec"]["nodeName"]}, '
        f'since {pod["status"]["startTime"]}')
    assert log.gateway_at
    say(f'ok    its log says it is on Discord (last news {log.gateway_at:%Y-%m-%d %H:%M} UTC), '
        f'and {log.faxes} faxes worked')
    if log.errors:
        say(f'note  the last fax may have failed: {log.errors[-1]} at {log.error_at:%Y-%m-%d %H:%M} UTC')
    if restarts := pod['status']['containerStatuses'][0]['restartCount']:
        say(f'note  the container has restarted {restarts} times')
    if health:
        for name, check in health['checks'].items():
            say(f'ok    /healthz: {name}: {check["detail"]}')
    else:
        say('note  it serves no /healthz, so its log is the only sign that it is on '
            'Discord, and nothing here says whether the printer is on')
    if receipt:
        print_receipt(pod, running)
        say('ok    sent a receipt to the printer')


def sha_argument(text: str) -> str:
    if not re.fullmatch(r'[0-9a-f]{7,40}', text):
        raise argparse.ArgumentTypeError('expected 7 to 40 hex digits')
    return text


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog='e2e/verify-live', description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--expect-sha', type=sha_argument, metavar='SHA',
                        help='this commit must be running (default: the newest image)')
    parser.add_argument('--wait', type=float, metavar='MIN',
                        help='how long to wait for that (default: 20 with --expect-sha, else 0)')
    parser.add_argument('--print', action='store_true', dest='receipt',
                        help='also print "deploy ok <sha>" on the real printer')
    parser.add_argument('--health-port', type=int, default=8080, metavar='PORT',
                        help='where the bot serves /healthz (default: %(default)s)')
    args = parser.parse_args(argv)
    minutes = args.wait if args.wait is not None else (20 if args.expect_sha else 0)
    try:
        find_kubectl()
        verify(args.expect_sha, minutes, args.health_port, args.receipt)
    except Failed as e:
        say(f'FAIL  {e}')
        return 1
    except Unusable as e:
        say(f'ERROR {e}')
        return 2
    say('PASS')
    return 0


if __name__ == '__main__':
    sys.exit(main())
