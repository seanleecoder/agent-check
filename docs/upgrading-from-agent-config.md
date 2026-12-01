# Upgrading from agent-config

This applies only if you installed agent-check through the author's earlier agent-config
toolkit, before agent-check became its own repository. Everyone else can ignore it.

## What the installer recognises

agent-config's `install.sh` generated `${XDG_DATA_HOME:-~/.local/share}/agent-config/bin/agent-check`,
a two-line wrapper that execs `.../agent-config/toolkit/run-check.sh` and usually comes first on
`PATH`. `install-checks.py` recognises exactly that generated wrapper, and only at that path: it
regenerates the expected bytes and compares them, without executing the file. Any other file
there is refused.

## Upgrade

```bash
python3 -B agent-check/install-checks.py
```

1. The old wrapper is copied to its own file under `~/.local/state/agent-check/backups/`, and the
   upgrade is recorded there.
2. The new command is installed (default `~/.local/bin/agent-check`) and must run one trivial
   check successfully.
3. Only then is the old wrapper removed. If the new command's directory is not on `PATH`, the old
   wrapper is kept so a command stays available; add the directory to `PATH` and rerun to finish.

A failure at any step leaves a working command. With `--bin-dir` naming agent-config's bin
directory, the old wrapper is backed up and replaced in place; a later default install can then
move that wrapper to the default destination as another reversible upgrade.

An existing managed Claude Code rule (`~/.claude/rules/agent-checks.md`) that names agent-config's
`toolkit/run-check.py` is refreshed to name this checkout's `run-check.py`, keeping its interpreter
and the text around the block. The previous version is saved under
`~/.local/state/agent-check/check-guidance-backups/` and its path is printed. A refresh that fails
only warns; the command install stays usable. Rerun with `--guidance` after fixing what the
warning names.

Install, rollback and guidance writes take one lock per home directory; if another invocation
holds it, retry when it finishes.

## Roll back

```bash
python3 -B agent-check/install-checks.py --rollback
```

This undoes the newest recorded upgrade: it restores the old wrapper (bytes and mode) and removes
the new command only if that upgrade created it. Each upgrade is recorded, so running it again
undoes the one before. `--rollback --bin-dir DIR` refuses unless the newest upgrade installed into
DIR. Rollback refuses symlinked commands and backups and keeps the record; if a different file
now sits where the old wrapper is restored, move it aside and rerun.

Rollback does not touch the Claude Code rule. To restore the rule as it was before a refresh, copy
the saved version back:

```bash
ls -t ~/.local/state/agent-check/check-guidance-backups/       # newest first
cp ~/.local/state/agent-check/check-guidance-backups/claude-checks.TIMESTAMP.XXXX \
   ~/.claude/rules/agent-checks.md
```

For a full return to the pre-split setup, run agent-config's own installer with its `--guidance`
step from that checkout.

## Compatibility kept for these installs

- The guidance block keeps its `agent-config:checks` markers so existing blocks are recognised.
- `INSTALLER_CAPABILITIES` advertises `refresh-managed-guidance`, which agent-config's installer
  probes before relying on the refresh.
- `lib/wrapper.sh` generates byte-for-byte the same wrappers as agent-config's copy, which is how
  old wrappers are recognised.
