# fax.frizzle.lol

## dev

Bazel builds, tests and publishes everything. It and uv are pinned in
`aqua.yaml`: `aqua install` ([aqua](https://aquaproj.github.io/)). It also needs
a C compiler (on a Mac, `xcode-select --install`).

```sh
bazel test //...                     # pytest, flake8, isort, autopep8, mypy
bazel run //:image.load              # the image, into podman/docker as fax.frizzle.lol:dev
tools/ci/smoke-image.sh              # load it and check its parts
e2e/run fax.frizzle.lol:dev          # send it faxes, with a fake Discord and printer
```

For quick local use, `uv run` works too (`uv run python bot.py`,
`uv run isort .`). The renderer needs the UnifontEX font. The devcontainer has
it; elsewhere, point to Bazel's copy:

```sh
bazel build @unifontex//file
export UNIFONTEX_PATH="$(bazel info output_base)/external/+http_file+unifontex/file/unifontex.ttf"
uv run pytest
```

## Dependencies

Nothing less than 24 hours old is used; `tools/ci/check-cooldown.py` checks
every pin.

- Python packages: edit `pyproject.toml`, then `uv lock`
  (`uv lock --upgrade` for updates). Bazel reads `uv.lock`. A package that the
  code imports also goes in `deps` in `BUILD.bazel`.
- The end-to-end tests' packages: the same in `e2e/`.
- Python itself: the release in `MODULE.bazel`, with `.python-version`.
- The image's base, `tools/images/python/apko.yaml` ([Wolfi](https://wolfi.dev)
  packages), and the devcontainer's packages: `tools/ci/refresh-wolfi-locks.sh`.
  A weekly workflow opens a pull request with it; press "Approve workflows to
  run" there (or close and reopen it) to start CI.
- Bazel (`.bazelversion`) and its modules (`MODULE.bazel`): by hand.

## Image

`ghcr.io/frizzle-chan/fax.frizzle.lol`, for linux/amd64 and linux/arm64, built
from `//:image`. GitHub Actions pushes it from `main` once that very image has
passed the end-to-end tests on both. What is pushed is deployed at once; then

```sh
e2e/verify-live --expect-sha $(git rev-parse HEAD)
```

waits until it runs and checks that it is well, without printing. See
[e2e/README.md](e2e/README.md), also for what the tests don't cover.

## Health

`GET /healthz` on port 8080 (`HEALTH_PORT`) says which commit is running, whether
the bot is on Discord, and whether the printer is online and has paper. It is 200
if all is well and 503 if not. If the port can't be had, the bot says so and faxes
without it.

It asks the printer only when it is asked itself, at most every 30 seconds, never
during a print job, and never prints. A fax that comes in meanwhile waits a second
at most. Don't use it as a liveness probe: a restart doesn't refill the paper.
