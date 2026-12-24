"""Install the agent-check command, and optionally Claude Code's managed check guidance.

The command goes to ~/.local/bin/agent-check unless --bin-dir says otherwise. It is a
two-line wrapper naming this device's Bash and this checkout's run-check.sh. Any other
file already there is left alone and the install refused. The command must run one
trivial check before the install reports success.
"""
import argparse
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile

if sys.version_info < (3, 11):  # The guidance names this interpreter: it must run agent-check.
    print(f'install-checks: Python 3.11+ required; {sys.executable} is '
          f'{sys.version_info[0]}.{sys.version_info[1]}. Run this installer with python3.11 or newer.',
          file=sys.stderr)
    raise SystemExit(1)

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / 'lib'))
import check_env  # noqa: E402

# Named after the toolkit agent-check came from; existing blocks carry them.
BEGIN = '<!-- agent-config:checks:start -->'
END = '<!-- agent-config:checks:end -->'


def warn(message):
    print(f'install-checks: warning: {message}', file=sys.stderr)


def wrapper(source):
    """The exact bytes lib/wrapper.sh generates for source."""
    bash = shutil.which('bash')
    if not bash:
        raise RuntimeError('native Bash is required to install agent-check')
    with tempfile.TemporaryDirectory(prefix='agent-check-') as temporary:
        path = Path(temporary) / 'agent-check'
        subprocess.run([bash, '-c', 'source "$1"; install_bash_wrapper "$2" "$3"', '_',
                        str(ROOT / 'lib/wrapper.sh'), str(source), str(path)], check=True)
        return path.read_bytes()


def smoke(target):
    """The installed command must start a check and keep its exit status."""
    try:
        result = subprocess.run([str(target), '--timeout', '60', '--', shutil.which('bash'), '-c', 'exit 7'],
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, errors='replace',
                                timeout=90)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError(f'{target} could not run a check: {error}') from None
    if result.returncode != 7:
        detail = (result.stderr.strip().splitlines() or [f'exit {result.returncode}'])[-1]
        raise RuntimeError(f'{target} could not run a check ({detail})')


def install(bin_dir):
    directory = Path(os.path.realpath(Path(bin_dir).expanduser()))
    directory.mkdir(parents=True, exist_ok=True)
    target, wanted = directory / 'agent-check', wrapper(ROOT / 'run-check.sh')
    if os.path.lexists(target):
        if target.is_symlink() or not target.is_file() or target.read_bytes() != wanted:
            raise RuntimeError(f'refusing to replace an unrelated command: {target}')
        target.chmod(0o755)
        smoke(target)
    else:
        handle = open(target, 'xb')  # Never overwrites a command created meanwhile.
        try:
            with handle:
                handle.write(wanted)
            target.chmod(0o755)
            smoke(target)
        except BaseException:
            target.unlink(missing_ok=True)
            raise
    found = shutil.which('agent-check')
    if not found or os.path.realpath(found) != str(target):
        warn(f'`agent-check` runs {found or "nothing"}, not {target}: put {directory} first on PATH')
    return target


def write_guidance(home, refresh=False):
    """Write the managed block, keeping other text. refresh only updates a block of this checkout."""
    path = Path(home) / check_env.CHECK_GUIDANCE
    if path.is_symlink():
        raise RuntimeError(f'refusing to change a symlink: {path}')
    old = path.read_bytes().decode() if path.exists() else ''
    managed = BEGIN in old or END in old
    if refresh and not managed:
        return None
    python, start, end = sys.executable, 0, 0
    if managed:
        start, end = old.find(BEGIN), old.find(END) + len(END)
        if old.count(BEGIN) != 1 or old.count(END) != 1 or start > end:
            raise RuntimeError(f'invalid managed check guidance markers: {path}')
    elif old:
        raise RuntimeError(f'refusing to replace unrelated check guidance: {path}')
    if refresh:  # Keep the interpreter chosen at the first install.
        runner = re.escape(shlex.quote(str(ROOT / 'run-check.py')))
        match = re.search(rf'`([^`\n]+) -B {runner} -- ', old[start:end])
        if not match:
            raise RuntimeError(f'the managed block in {path} names another checkout; rerun with --guidance')
        python = shlex.split(match[1])[0]
        if not os.access(python, os.X_OK):
            raise RuntimeError(f'the interpreter named in {path} is gone; rerun with --guidance')
    new = old[:start] + BEGIN + '\n' + check_env.guidance(python) + END + (old[end:] if managed else '\n')
    if new != old:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, staged = tempfile.mkstemp(prefix='.agent-checks-', dir=path.parent)
        try:
            with os.fdopen(fd, 'wb') as handle:
                handle.write(new.encode())
            if managed:
                shutil.copymode(path, staged)
            os.replace(staged, path)
        except BaseException:
            os.unlink(staged)
            raise
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--bin-dir', help='directory for the agent-check command (default ~/.local/bin)')
    parser.add_argument('--guidance', action='store_true',
                        help="also write Claude Code's managed check guidance (~/.claude/rules/agent-checks.md)")
    args = parser.parse_args()
    try:
        print(install(args.bin_dir or Path.home() / '.local/bin'))
        if args.guidance:
            print(write_guidance(Path.home()))
        elif not args.bin_dir:
            try:
                write_guidance(Path.home(), refresh=True)
            except (RuntimeError, OSError, ValueError) as error:
                warn(f'the check guidance was not refreshed: {error}')
    except (RuntimeError, OSError, subprocess.CalledProcessError, ValueError) as error:
        print(f'install-checks: {error}', file=sys.stderr)
        raise SystemExit(1)


if __name__ == '__main__':
    main()
