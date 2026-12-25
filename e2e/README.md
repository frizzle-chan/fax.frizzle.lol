# End-to-end tests

Both need [uv](https://docs.astral.sh/uv/). This is a uv project of its own,
apart from the app's; `e2e/check` lints and tests it.

## Before a deploy: `e2e/run <image>`

```sh
bazel run //:image.load
e2e/run fax.frizzle.lol:dev
e2e/run fax.frizzle.lol:dev --baseline ghcr.io/frizzle-chan/fax.frizzle.lol:main
```

Runs the image in podman or docker next to a fake Discord and a fake receipt
printer, with no way out to the internet. People send it faxes, and
`fax_test.py` checks the bytes that reach the printer. It takes under half a minute
on an idle machine. CI runs it on every image before it is pushed.

- The page must match `golden/page.png` dot for dot where there is text, and
  about as dark where there are pictures. Did you change the layout on purpose?
  `e2e/run <image> --update-golden`, and look at the new picture before you commit.
- `--baseline <image>` compares with what another image prints right now.
- `--expect-sha <sha>`: `/healthz` must report that commit; only an image built
  with `--config=release` knows it. Images from before `/healthz` fail
  `test_healthz` with or without it.
- An image named with a registry is pulled first, as a tag like `main` may be old
  on your machine. Offline, or without a login: `E2E_NO_PULL=1`. The summary says
  which image it was in the end.
- The bot must still run when all is done, and must not have printed a traceback
  that no test caused.
- `E2E_ARTIFACTS=<dir>` keeps the page and the logs. More options go to pytest.

## After a deploy: `e2e/verify-live`

```sh
e2e/verify-live                                      # is the newest image running, and well?
e2e/verify-live --expect-sha $(git rev-parse HEAD)   # wait up to 20 minutes for this commit
```

Exits with 0 if all is well, 1 with the reason if not, and 2 if it could not
check. It only reads: Flux and the Deployment, the pod's log (never shown, it can
hold private messages) and the pod's `/healthz`. That one is required if git says
that the deployed commit has it.

It needs a `kubectl` that reaches the cluster. `e2e/.env`, shell code that git
ignores, can set what that takes on your machine: `KUBECONFIG`, `KUBECTL` (its
path), or `AQUA_GLOBAL_CONFIG` (an `aqua.yaml` that has kubectl).

Not every commit makes an image: see `paths-ignore` in the workflow.

## Not covered

- Real Discord messages (bots may not message bots) and the real printer.
  `/healthz` asks the printer if it is online and has paper. `verify-live --print`
  prints "deploy ok <sha>" on it, from inside the pod.
- A bot that dies more than about 20 s after its start passes `e2e/run`;
  `verify-live` wants 90 s from a new pod.
- A printer that is switched off, rather than refusing connections. Known bug: the
  bot then hangs for up to a minute, and `/fax` doesn't get its answer in time.
- Known bug: the bot ignores SIGTERM, so each deploy waits 30 s for the old pod.

## Files

- `core/`: the fake Discord and the sandbox, shared with mudd and frizzle-phone.
- `fake_printer.py`, `escpos_stream.py`: the printer and the reader of its paper.
  `printer_box.py` puts the printer in its own container.
- `trust_store.py`, `discord-chain.pem`: does the image have the root certificates
  it needs for the real Discord? The fake one cannot tell.
- `page.py`: compares pages. `verify_live_test.py`: tests of the live check.
- The image that the fakes run in is pinned in `run`; update it by hand.
