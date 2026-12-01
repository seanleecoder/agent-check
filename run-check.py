"""Run one explicit check, preserving its result even when displaying a log tail."""
import argparse
import math
import os
from pathlib import Path
import re
import sys

if sys.version_info < (3, 11):  # Before importing the library, which needs 3.11.
    print(f'agent-check: blocked (Python 3.11+ required; {sys.executable} is '
          f'{sys.version_info[0]}.{sys.version_info[1]})', file=sys.stderr)
    raise SystemExit(125)

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / 'lib'))
import check_env  # noqa: E402
import check_run  # noqa: E402

# The one launcher spelling recognised for the bundled runner: python, python3 or python3.N,
# then only these no-argument flags (combinable) or -W/-X with an argument, then the script.
LAUNCHER = re.compile(r'python(3(\.\d+)?)?')
FLAGS = set('BEIsSuOqbdvx')
# The coordinator gives its workers 3 s after SIGTERM (check-unittest.py STOP_GRACE), then
# removes its scratch; the default 3 s would kill it before that.
RUNNER_GRACE = 5


def bundled_runner(command, cwd):
    """True when command runs this checkout's check-unittest.py directly, whose exit 125
    means blocked. Anything else, including any doubt, is an ordinary command."""
    if not LAUNCHER.fullmatch(os.path.basename(command[0])):
        return False
    args = iter(command[1:])
    for arg in args:
        if arg in ('-W', '-X'):
            next(args, None)
        elif arg.startswith(('-W', '-X')) and len(arg) > 2:
            continue
        elif arg.startswith('-') and len(arg) > 1:
            if not set(arg[1:]) <= FLAGS:
                return False
        else:
            try:
                return os.path.samefile(Path(cwd) / arg, ROOT / 'check-unittest.py')
            except OSError:
                return False
    return False


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--log', help='capture output here, then display its tail')
    parser.add_argument('--tail', type=int, default=20)
    parser.add_argument('--timeout', type=float, default=900)
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ['--'] else args.command
    if not command or not math.isfinite(args.timeout) or args.timeout <= 0 or args.tail < 0:
        parser.error('supply a command after --, a finite positive timeout, and a nonnegative tail')
    runner = bundled_runner(command, Path.cwd())
    return check_run.run(command, timeout=args.timeout, log=args.log, tail=args.tail,
                         blocked_exit=check_env.BLOCKED if runner else None,
                         grace=RUNNER_GRACE if runner else None)


if __name__ == '__main__':
    raise SystemExit(main())
