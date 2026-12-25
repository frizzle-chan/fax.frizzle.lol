"""
GET /healthz: is the bot on Discord, and could it print?

Answers 200 if every check passes and 503 if one fails, with JSON that says
which. Do not make it a liveness probe: restarting the bot does not refill the
paper.
"""
import asyncio
import contextlib
import math
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Union

import discord
from aiohttp import web

DEFAULT_HEALTH_PORT = 8080

# "Transmit real-time status" (DLE EOT n) for n = 1, 2 and 4. A printer answers
# each with one byte, right away, even while it prints. They only ask: nothing is
# printed, fed or cut, and nothing in the printer's buffer is touched.
STATUS_REQUESTS = b'\x10\x04\x01' b'\x10\x04\x02' b'\x10\x04\x04'


@dataclass(frozen=True)
class HealthCheck:
    ok: bool
    detail: str


def get_git_commit() -> str:
    """The commit the image was built from, which the build leaves in its workdir."""
    try:
        return Path('.commit_sha').read_text().strip()
    except OSError:
        return 'unknown'


def check_discord(client: discord.Client) -> HealthCheck:
    if client.is_closed():
        return HealthCheck(False, 'gateway connection is closed')
    if not client.is_ready():
        return HealthCheck(False, 'waiting for gateway READY')
    # While it waits to reconnect, the client still calls itself ready.
    if not client.ws.open:
        return HealthCheck(False, 'lost the gateway connection')
    if not math.isfinite(client.latency):
        return HealthCheck(False, 'no gateway heartbeat recorded yet')
    return HealthCheck(True, f'connected, heartbeat {client.latency * 1000:.0f}ms')


def read_status(printer: int, offline: int, paper: int) -> HealthCheck:
    """What the answers to STATUS_REQUESTS mean."""
    problems = []
    if offline & 0x04:
        problems.append('cover is open')
    if paper & 0x60:
        problems.append('out of paper')
    if offline & 0x40:
        problems.append('error')
    if printer & 0x08 and not problems:
        problems.append('offline')
    if problems:
        return HealthCheck(False, ', '.join(problems))
    return HealthCheck(True, 'online, paper low' if paper & 0x0c else 'online, has paper')


class PrinterCheck:
    """Asks the printer for its status, at most once per `max_age` seconds.

    The printer may serve one connection at a time, so this shares the lock of
    the print jobs, and does not even queue up behind one. A fax that comes in
    meanwhile waits until the printer has answered, for `timeout` seconds at most;
    /fax has to answer Discord within 3.
    """

    def __init__(self, host: str, port: int, lock: asyncio.Lock,
                 timeout: float = 1, max_age: float = 30) -> None:
        self._host = host
        self._port = port
        self._lock = lock
        self._timeout = timeout
        self._max_age = max_age
        self._last: Optional[HealthCheck] = None
        self._asked_at = 0.0

    async def __call__(self) -> HealthCheck:
        if self._lock.locked():
            return self._last or HealthCheck(True, 'busy')
        async with self._lock:
            if self._last is None or time.monotonic() - self._asked_at > self._max_age:
                self._last = await self._ask()
                self._asked_at = time.monotonic()
            return self._last

    async def _ask(self) -> HealthCheck:
        writer = None
        try:
            async with asyncio.timeout(self._timeout):
                reader, writer = await asyncio.open_connection(self._host, self._port)
                writer.write(STATUS_REQUESTS)
                answer = await reader.readexactly(3)
        except (OSError, EOFError) as e:
            if writer is None:
                return HealthCheck(False, f'unreachable: {type(e).__name__}')
            # Not every network interface passes answers back.
            return HealthCheck(True, 'accepts connections, but does not tell its status')
        finally:
            if writer is not None:
                # Hang up before the next print job calls
                writer.close()
                with contextlib.suppress(OSError):
                    await writer.wait_closed()
        return read_status(*answer)


class HealthServer:
    def __init__(self, client: discord.Client, printer: PrinterCheck,
                 port: Union[int, str]) -> None:
        self._client = client
        self._printer = printer
        self._port = port

    async def start(self) -> Optional[web.AppRunner]:
        """Never raises: if the port is taken, say, the bot must still fax."""
        app = web.Application()
        app.router.add_get('/healthz', self.handle)
        runner = web.AppRunner(app, access_log=None)
        try:
            await runner.setup()
            await web.TCPSite(runner, port=int(self._port)).start()
        except Exception as e:
            print(f'No health endpoint on port {self._port}: {e}')
            await runner.cleanup()
            return None
        print(f'Health endpoint listening on port {self._port}')
        return runner

    async def handle(self, request: web.Request) -> web.Response:
        checks = {'discord': check_discord(self._client), 'printer': await self._printer()}
        ok = all(check.ok for check in checks.values())
        body = {
            'status': 'ok' if ok else 'unhealthy',
            'commit': get_git_commit(),
            'checks': {name: {'ok': c.ok, 'detail': c.detail} for name, c in checks.items()},
        }
        return web.json_response(body, status=200 if ok else 503)
