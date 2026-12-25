#!/usr/bin/env bash
# Check what neither `bazel test` nor e2e/run does: the parts of the image, and
# how it starts and stops. Needs docker or podman. Never logs in to Discord or
# prints.
#
#   tools/ci/smoke-image.sh           # build and load //:image, and check that
#   tools/ci/smoke-image.sh <image>   # check an image that is already loaded
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
docker=$(command -v docker || command -v podman)
image=${1:-fax.frizzle.lol:dev}
name=fax-smoke-$$
trap '"$docker" rm -f "$name" >/dev/null 2>&1 || true' EXIT

[[ $# -gt 0 ]] || bazel run //:image.load

echo "--- without settings it says which are missing, and exits 1"
status=0
out=$("$docker" run --rm "$image" 2>&1) || status=$?
echo "$out"
[[ $status == 1 && $out == "Error: The following required environment variables"* ]]

# python-escpos makes a temporary directory at import, hence /tmp.
echo "--- its parts load, on a read-only root"
"$docker" run --rm -i --read-only --tmpfs /tmp -e TZ=America/Chicago --entrypoint python "$image" - <<'PY'
import ctypes
import os
import ssl
import sys
from datetime import datetime, timezone
from pathlib import Path

import requests

assert sys.version_info[:2] == (3, 15), sys.version
assert (os.getuid(), os.getgid(), os.getcwd()) == (1000, 1000, "/app")
print("commit", Path("/app/.commit_sha").read_text())

libraries = [p for p in Path("/app/bot.runfiles").rglob("*.so*") if p.is_file()]
for library in libraries:
    ctypes.CDLL(str(library))
print(len(libraries), "native libraries load")

# Pictures are downloaded with requests, which brings its own root certificates.
# e2e/run can't tell if they are missing: it replaces them with its own.
roots = ssl.create_default_context(cafile=requests.certs.where()).get_ca_certs()
print(len(roots), "root certificates for requests")
assert len(roots) > 100

from fax_frizzle import faxes  # noqa: E402

# In summer time; e2e/run prints a winter date.
fax = faxes.Fax(
    user_name="smoke",
    user_avatar=faxes.Image.open(faxes.current_dir / "img/question.png"),
    text="",
    ts=datetime(2026, 7, 1, 18, tzinfo=timezone.utc),
    image_attachments=[],
)
assert fax.human_ts == "Wed, Jul 1st, 2026 1:00PM", fax.human_ts
PY

echo "--- it can write to its working directory"
"$docker" run --rm --entrypoint sh "$image" -c 'touch /app/pid && mkdir /app/data && ls -ld /app'

echo "--- Python is process 1 and gets signals"
# 192.0.2.1 leads nowhere (RFC 5737), so the bot sits waiting for Discord.
"$docker" run -d --name "$name" --add-host discord.com:192.0.2.1 -e DISCORD_TOKEN=x \
    -e PRINTER_HOST=127.0.0.1 -e PRINTER_PROFILE=TM-T88III "$image" >/dev/null
sleep 3
"$docker" exec "$name" sh -c 'readlink /proc/1/exe; tr "\0" " " < /proc/1/cmdline; echo'
[[ $("$docker" exec "$name" readlink /proc/1/exe) == */python3* ]]
"$docker" kill -s INT "$name" >/dev/null
for _ in $(seq 10); do
    [[ $("$docker" inspect -f '{{.State.Running}}' "$name") == false ]] && break
    sleep 1
done
"$docker" logs "$name" 2>&1 | tail -3
[[ $("$docker" inspect -f '{{.State.Running}}' "$name") == false ]]
echo "smoke test passed"
