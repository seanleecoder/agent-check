# Security

## Reporting a vulnerability

Please report vulnerabilities privately through this repository's **Security** tab
(**Report a vulnerability**), not in a public issue. Include the version
(`agent-check --version`) or commit, your platform, and the steps that reproduce the problem.

## What agent-check protects, and what it does not

agent-check is a convenience wrapper, not a sandbox.

- The check runs with the caller's user, privileges, environment (including any credentials in
  it), network access and filesystem. agent-check adds no isolation.
- Process cleanup covers the check's process group. A descendant that starts its own session or
  process group escapes it, and killing agent-check with SIGKILL prevents cleanup.
- `--log PATH` truncates PATH and writes everything the check prints into it. Choose a path only
  you can read.
- The installer trusts your home directory and `PATH`: it writes `~/.local/bin/agent-check` (or
  `--bin-dir`), `~/.local/state/agent-check/` and, with `--guidance`, `~/.claude/rules/`. It refuses
  to replace files it did not generate and does not follow symlinked commands.
- `check-unittest.py` keeps duration hints only in a cache directory that belongs to you and is
  not writable by group or others; otherwise it runs without them.

Reports about these documented limits are welcome as feature requests; a way around a protection
listed here is a vulnerability.
