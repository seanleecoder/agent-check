# AGENTS.md — agent-check

`agent-check` runs one explicit check (lint, tests, typecheck, build), reports it as
passed, failed or blocked without losing the exit status, and repairs the child's
runtime on Termux. It also provides a small helper library other projects import from
`lib/`: `check_env`, `check_run` and `procgroup`.

Other projects put `<agent-check>/lib` on `sys.path` and may record these files by
path (`lib/<name>.py`, `check-guidance.md.in`): keep that layout. The README's
Library table is the supported surface; list any change to it, and to the command
line, in CHANGELOG.md (under **Breaking** when it can break a caller).

## Rules

1. Run the suite before committing:
   `python3 -B run-check.py --blocked-exit 125 -- python3 -B check-unittest.py tests --jobs 4`.
   An empty collection is a failure.
2. Every scripted edit asserts its anchor; every "0 hits" result is paired with a
   probe that returns hits.
3. The installer never replaces a command it did not generate, and leaves files an
   older installer wrote (an earlier toolkit's wrapper, upgrade records) alone.
4. Never change the bytes `lib/wrapper.sh` generates: the installer recognises its
   own command by regenerating them, and existing installs contain them.
5. Tests must hold on Linux, macOS and Termux: use `tests/process_probe.py` for
   process state, synchronise on readiness rather than sleeping, and skip a
   platform-specific test explicitly with a reason.
6. `check_env.VERSION` equals the newest CHANGELOG.md heading; a test enforces it.
