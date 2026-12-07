"""Environment repair for explicit check subprocesses; never mutate the caller."""
import os
from pathlib import Path
import shlex
import shutil
import sys
import tempfile

# The release, kept equal to the newest CHANGELOG.md heading and the release tag.
VERSION = '0.2.0'
TOOLKIT = Path(__file__).resolve().parents[1]
GUIDANCE_TEMPLATE = TOOLKIT / 'check-guidance.md.in'
# A missing prerequisite, distinct from a failed check. Only our own runners use it.
BLOCKED = 125
# Where install-checks.py writes Claude Code's managed check guidance, relative to HOME.
# Tools that launch Claude without the guidance exclude this file.
CHECK_GUIDANCE = '.claude/rules/agent-checks.md'


class Unavailable(RuntimeError):
    pass


def check_command(python=None):
    """The one spelling of the wrapper that installed guidance and other tools' prompts name."""
    return shlex.join([python or sys.executable, '-B', str(TOOLKIT / 'run-check.py')])


def guidance(python=None):
    """The shared check guidance, naming check_command(); installed rules and prompts both use it."""
    template = GUIDANCE_TEMPLATE.read_text()
    if template.count('__CHECK_COMMAND__') != 1:
        raise RuntimeError('check guidance must contain one command anchor')
    return template.replace('__CHECK_COMMAND__', check_command(python))


def status(code, blocked_exit=None):
    return 'passed' if code == 0 else 'blocked' if code == blocked_exit else 'failed'


def prefix(env):
    return Path(env.get('PREFIX') or sys.base_prefix)


def scratch(env=None, outside=None):
    """A writable temporary directory in a system root outside Git checkouts and reviewed trees."""
    env = os.environ if env is None else env
    candidates = [env.get('TMPDIR'), str(prefix(env) / 'tmp')]
    try:
        candidates.append(tempfile.gettempdir())
    except OSError:
        pass
    candidates.append('/tmp')
    outside = outside and Path(outside).resolve()
    for candidate in dict.fromkeys(p for p in candidates if p):
        try:
            root = Path(candidate).resolve()
            if outside and root.is_relative_to(outside):
                continue
            # Inspect each candidate, not cwd: it may belong to another checkout,
            # or an outer checkout when cwd is a nested repo or disposable copy.
            if any((parent / '.git').exists() for parent in (root, *root.parents)):
                continue
            # Prove writability by creating the directory, not by checking permissions.
            return tempfile.TemporaryDirectory(prefix='agent-check-', dir=root)
        except (OSError, ValueError):
            continue
    raise Unavailable('no writable system scratch directory outside Git checkouts; check TMPDIR and PREFIX/tmp')


def command(argv, cwd, env=None):
    """A fresh native Bash loads termux-exec BEFORE executing a script's shebang."""
    if not argv:
        raise Unavailable('no check command supplied')
    result = dict(os.environ if env is None else env)
    search_path = os.pathsep.join(str(Path(cwd) / part) for part in
                                  result.get('PATH', os.defpath).split(os.pathsep))
    executable = Path(cwd) / argv[0] if '/' in argv[0] else shutil.which(argv[0], path=search_path)
    if not executable or not Path(executable).is_file() or not os.access(executable, os.X_OK):
        raise Unavailable(f'check executable unavailable: {argv[0]}')
    with scratch(result) as probe:
        result['TMPDIR'] = str(Path(probe).parent)
    root = prefix(result)
    bash = root / 'bin/bash'
    preload = root / 'lib/libtermux-exec-ld-preload.so'
    if preload.is_file():
        if not bash.is_file() or not os.access(bash, os.X_OK):
            raise Unavailable(f'native Termux Bash unavailable: {bash}')
        existing = result.get('LD_PRELOAD', '')
        if str(preload) not in existing.replace(':', ' ').split():
            result['LD_PRELOAD'] = str(preload) + (' ' + existing if existing else '')
        # Exporting in an already-running Bash does not load an exec interceptor.
        return [str(bash), '-c', 'exec "$@"', 'agent-check', *argv], result
    return list(argv), result
