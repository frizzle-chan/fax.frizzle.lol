"""
Would the image trust the real Discord? No other test can tell: to talk to the
fake one, an image gets our throwaway CA *instead of* its own certificates.

So this server presents the real discord.com chain (discord-chain.pem; it is
public). It has no key for it and cannot go on, but by then OpenSSL has judged the
chain, and the bot dies with what it thought. OpenSSL looks for the root before it
looks at dates, so it does not matter that the chain expires.

To refresh it: openssl s_client -connect discord.com:443 -showcerts
"""
import re
import socket
import ssl
import struct
import threading
from pathlib import Path
from typing import Optional

CHAIN = Path(__file__).with_name('discord-chain.pem')


def trusted(output: str) -> Optional[bool]:
    """What a client's error message says about the root; None if nothing."""
    if re.search('unable to get (local )?issuer certificate|self.signed certificate', output):
        return False
    # Got past the root, and then missed our key exchange or saw the date.
    if re.search('unexpected.message|certificate has expired', output, re.I):
        return True
    return None


def _sized(data: bytes, size: int = 3) -> bytes:
    return len(data).to_bytes(size, 'big') + data


def _hello() -> bytes:
    """ServerHello, Certificate, ServerHelloDone, in TLS 1.2, where they need no key."""
    pem = re.findall('-----BEGIN.+?-----END CERTIFICATE-----', CHAIN.read_text(), re.S)
    chain = b''.join(_sized(ssl.PEM_cert_to_DER_cert(cert)) for cert in pem)
    # version, random, no session, ECDHE-ECDSA-AES128-GCM-SHA256, no compression,
    # extension "secure renegotiation"
    server = b'\x03\x03' + 32 * b'e' + b'\0' + b'\xc0\x2b' + b'\0' + _sized(b'\xff\x01\0\x01\0', 2)
    messages = [bytes([kind]) + _sized(body)
                for kind, body in ((2, server), (11, _sized(chain)), (14, b''))]
    return b''.join(struct.pack('>BHH', 22, 0x0303, len(m)) + m for m in messages)


class ChainServer:
    def __init__(self, host: str) -> None:
        self._socket = socket.create_server((host, 0))
        self.port: int = self._socket.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def __enter__(self) -> 'ChainServer':
        return self

    def __exit__(self, *exc: object) -> None:
        self._socket.close()

    def _serve(self) -> None:
        while True:
            try:
                client, _ = self._socket.accept()
            except OSError:
                return  # closed
            with client:
                client.settimeout(10)
                try:
                    client.recv(65536)  # ClientHello
                    client.sendall(_hello())
                    while client.recv(65536):
                        pass
                except OSError:
                    pass  # what counts is what the client says
