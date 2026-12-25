"""
The fake printer as a little machine of its own: runs in a container (stdlib
only), so that the bot finds it where a real one is, on port 9100 of a host that
stays up. Switching it off closes that port, and the bot gets a real
"connection refused" (the test sandbox's relay would accept and then hang up).

It also answers the status requests a real printer answers (DLE EOT n), and keeps
them apart from print jobs: asking for the status never moves paper.

Port 9101 is the remote control used by the tests, see `Printer` in fax_test.py:
    GET /state, GET /jobs/<n>, POST /on, /off, /paper-out, /paper-ok
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import BaseRequestHandler
from typing import Any, List, Optional

from fake_printer import FakePrinter, _Server

PRINTER_PORT = 9100
CONTROL_PORT = 9101
STATUS_REQUEST = b'\x10\x04'  # DLE EOT, followed by one byte: which status


class State:
    def __init__(self) -> None:
        self.printer: Optional['StatusPrinter'] = None
        self.jobs: List[bytes] = []
        self.status_requests: List[str] = []  # one per connection, in hex
        self.paper = True


STATE = State()


def status_byte(which: int) -> int:
    """What a healthy TM-T88 answers; bits 1 and 4 are always set."""
    if STATE.paper:
        return 0x12
    # offline / stopped by paper-end / nothing under the paper sensors
    return {1: 0x12 | 0x08, 2: 0x12 | 0x20, 4: 0x12 | 0x60}.get(which, 0x12)


class _Handler(BaseRequestHandler):
    """Like fake_printer's: a job is complete when the sender hangs up."""

    def handle(self) -> None:
        asked = received = b''
        while True:
            try:
                chunk = self.request.recv(65536)
                if not chunk:
                    break
                received += chunk
                while received.startswith(STATUS_REQUEST) and len(received) > 2:
                    asked, received = asked + received[:3], received[3:]
                    self.request.sendall(bytes([status_byte(asked[-1])]))
            except OSError:
                break
        if asked:
            STATE.status_requests.append(asked.hex())
        if received:
            self.server.printer._record(received)  # type: ignore[attr-defined]


class StatusPrinter(FakePrinter):
    def __init__(self) -> None:
        super().__init__()
        # Same server, but on the port of a real printer and with status requests.
        self._server.server_close()
        self._server = _Server(('0.0.0.0', PRINTER_PORT), _Handler)
        self._server.printer = self  # type: ignore[attr-defined]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def _record(self, data: bytes) -> None:
        STATE.jobs.append(data)  # outlives switching the printer off and on


class Control(BaseHTTPRequestHandler):
    def log_message(self, *args: Any) -> None:
        pass

    def answer(self, body: bytes, status: int = 200) -> None:
        self.send_response(status)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path.startswith('/jobs/'):
            self.answer(STATE.jobs[int(self.path.rpartition('/')[2])])
        else:
            state = {'jobs': len(STATE.jobs), 'status_requests': STATE.status_requests}
            self.answer(json.dumps(state).encode())

    def do_POST(self) -> None:
        if self.path == '/off' and STATE.printer:
            STATE.printer.stop()
            STATE.printer = None
        elif self.path == '/on' and not STATE.printer:
            STATE.printer = StatusPrinter().start()  # type: ignore[assignment]
        elif self.path in ('/paper-out', '/paper-ok'):
            STATE.paper = self.path == '/paper-ok'
        self.answer(b'ok')


if __name__ == '__main__':
    control = HTTPServer(('0.0.0.0', CONTROL_PORT), Control)
    STATE.printer = StatusPrinter().start()  # type: ignore[assignment]
    print('printer ready', flush=True)
    threading.Thread(target=control.serve_forever).start()
