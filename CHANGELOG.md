# Changelog

agent-check follows [Semantic Versioning](https://semver.org). While the version is 0.x, a
minor release may change the command-line contract or the supported library surface (the
README's Library table); every such change is listed here under **Breaking**.

## 0.3.0 (unreleased)

### Breaking

- **`INSTALLER_CAPABILITIES` is removed.** To test for a recent enough agent-check, look for
  `--blocked-exit` in `run-check.py`. Update agent-config before agent-check: its older
  `install.sh` refuses an agent-check without that file.
- `install-checks.py` no longer saves the previous guidance under `~/.local/state/agent-check/`.
  It replaces only its own block and keeps the text around it.

### Changed

- `install-checks.py` is about a third of its size. It still never replaces a command it did not
  generate. One warning now covers a missing and a shadowed `agent-check` on `PATH`.

## 0.2.0 (2026-12-07)

agent-check narrows to the check wrapper, its unittest runner and the library those use.

### Breaking

- **A check's own "blocked" exit is declared, not recognised.** 0.1.0 reported exit 125 from
  the bundled `check-unittest.py` as blocked when it recognised the command line. Now any
  check's exit code counts as blocked only when you pass `--blocked-exit CODE`; without it,
  125 is a failure that keeps status 125. Migrate: `agent-check --blocked-exit 125 -- python3
  -B check-unittest.py ...`.
- **`lib/harness_config.py` and `lib/config_edit.py` are removed** from the supported library
  surface. They configured headless Claude Code runs and edited harness config files, which
  is outside a check wrapper; projects that used them keep their own copies.
  `harness_config.CHECK_GUIDANCE` moved to `check_env.CHECK_GUIDANCE` (same value).
- **The agent-config upgrade path is removed:** `install-checks.py --rollback`, moving the
  wrapper agent-config generated, and `docs/upgrading-from-agent-config.md`. The installer now
  leaves such a wrapper and any `~/.local/state/agent-check/backups/` upgrade records alone,
  and warns when another `agent-check` comes first on `PATH`. To undo a 0.1.0 upgrade, restore
  the wrapper from that directory by hand before deleting it (see the README's Uninstall).

### Added

- `--blocked-exit CODE` (1-255): the check's own exit code for a missing prerequisite.
- `agent-check --version` and `check_env.VERSION`.
- The managed guidance applies on every platform and explains `--blocked-exit`.

### Fixed

- macOS: a check that left an exited child for launchd to reap could be reported as
  `failed (process cleanup failed)`, because macOS refuses to signal a group of zombies.
- `install-checks.py` and `check-unittest.py` refuse Python older than 3.11 up front. The
  installer could otherwise succeed under an old `python3` and write guidance naming it.
- A new `--log` file is created readable only by you; an existing one keeps its mode.
- The installed command starts agent-check with `python -I`, so a project's `PYTHONPATH` cannot
  shadow its imports; the check still inherits `PYTHONPATH`.
- `check-unittest.py --durations` rejects negative values.

The 0.1.0 notes are in this file at the tag `v0.1.0`.
