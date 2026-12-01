# AGENTS.md — agent-check

`agent-check` runs one explicit check (lint, tests, typecheck, build) with its
child's Termux runtime repaired, and reports passed, failed or blocked without
losing the exit status. It also provides the small helper library other
checkouts import from `lib/`: `check_env`, `check_run`, `procgroup`,
`harness_config` and `config_edit`.

Consumers (the author's agent-config toolkit and consensus skill) put
`<agent-check>/lib` on `sys.path`. Consensus runtime provenance labels these
files `lib/<name>.py` and `check-guidance.md.in`: keep that layout. The README's
Library table is the supported surface; update it and the release notes with
any change to it.

## Rules

1. Run the suite before committing: `python3 -B check-unittest.py tests --jobs 4`
   (through `agent-check --` on Termux). An empty collection is a failure.
2. Every scripted edit asserts its anchor; every "0 hits" result is paired with a
   probe that returns hits.
3. The installer never replaces a command it did not generate. Keep the old
   agent-config wrapper recognition until no install predates the split.
4. `lib/wrapper.sh` duplicates `install_bash_wrapper` from agent-config's
   `toolkit/lib/portable.sh` on purpose; change both or neither.
5. Tests must hold on Linux, macOS and Termux: use `tests/process_probe.py` for
   process state, synchronise on readiness rather than sleeping, and skip a
   platform-specific test explicitly with a reason.
