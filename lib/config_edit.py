"""Editing a harness's user-level config files in place, for installers.

One copy of the parts that must not drift between the installers of checkouts
that import this library: parsing that refuses what it cannot read, the TOML
table header test their text edits stop at, and the backed-up atomic write.
Each installer still owns the key it edits.

Imported by path (`sys.path.insert(0, <agent-check>/lib)`),
because the installers run under `python3 -I`.
"""
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import time

TABLE = re.compile(r'\s*\[\[?[^\]]+\]\]?\s*(#.*)?$')  # A [table] or [[array]] header line.


def json_object(text):
    """The JSON object in text, {} for an empty file; anything else is a ValueError."""
    config = json.loads(text) if text.strip() else {}  # A parse error is reported by the caller.
    if not isinstance(config, dict):
        raise ValueError('not a JSON object')
    return config


def toml():
    """tomllib, or a ValueError the installers report as the reason."""
    try:
        import tomllib
    except ImportError:
        raise ValueError(f'needs Python 3.11+ for tomllib, this is {sys.version.split()[0]}') from None
    return tomllib


def write(path, old, new, backups, label):
    """True when the file changed. Atomic, backed up to backups/<label>-<time>-<pid>,
    mode preserved (0600 for a new file).

    No change, no write -- so --remove never creates a file. A symlinked config is
    written where it points, so the link survives."""
    if old == new:
        return False
    path = Path(os.path.realpath(path))
    mode = 0o600
    if path.exists():
        backups.mkdir(exist_ok=True)
        shutil.copy2(path, backups / f'{label}-{time.strftime("%Y%m%d%H%M%S")}-{os.getpid()}{path.suffix}')
        mode = path.stat().st_mode & 0o777
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + '.')
    try:
        with os.fdopen(fd, 'w') as handle:
            handle.write(new)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return True
