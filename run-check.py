"""Run one explicit check, preserving its result even when displaying a log tail."""
import argparse
import math
from pathlib import Path
import sys

if sys.version_info < (3, 11):  # Before importing the library, which needs 3.11.
    print(f'agent-check: blocked (Python 3.11+ required; {sys.executable} is '
          f'{sys.version_info[0]}.{sys.version_info[1]})', file=sys.stderr)
    raise SystemExit(125)

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / 'lib'))
import check_env  # noqa: E402
import check_run  # noqa: E402

# Cleanup grace for every check: check-unittest.py gives its workers 3 s after SIGTERM
# (STOP_GRACE), then removes its scratch, and other coordinators may need the same.
GRACE = 5


def exit_code(text):
    code = int(text)
    if not 1 <= code <= 255:
        raise ValueError(text)
    return code


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--version', action='version', version=f'agent-check {check_env.VERSION}')
    parser.add_argument('--log', help='capture output here, then display its tail')
    parser.add_argument('--tail', type=int, default=20)
    parser.add_argument('--timeout', type=float, default=900)
    parser.add_argument('--blocked-exit', type=exit_code, metavar='CODE',
                        help="the check's own exit code for a missing prerequisite (1-255): reported as "
                             'blocked, not failed; check-unittest.py uses 125')
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ['--'] else args.command
    if not command or not math.isfinite(args.timeout) or args.timeout <= 0 or args.tail < 0:
        parser.error('supply a command after --, a finite positive timeout, and a nonnegative tail')
    return check_run.run(command, timeout=args.timeout, log=args.log, tail=args.tail,
                         blocked_exit=args.blocked_exit, grace=GRACE)


if __name__ == '__main__':
    raise SystemExit(main())
