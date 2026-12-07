"""Run one explicit check, preserving its result even when displaying a log tail."""
from collections import deque
import os
from pathlib import Path
import signal
import subprocess
import sys

import check_env
import procgroup


class Cancelled(BaseException):
    def __init__(self, signum):
        self.signum = signum


def interrupt(signum, frame):
    raise Cancelled(signum)


def display(lines):
    """Write the tail straight to stdout's descriptor, through a duplicate of our own.

    Nothing waits in sys.stdout's buffer, so a reader that has gone away (`| head -n1`)
    cannot turn the interpreter's exit-time flush into exit 120. False if the reader went
    away; the check's result is the caller's either way."""
    try:
        sys.stdout.flush()
        fd = sys.stdout.fileno()
    except (AttributeError, ValueError, OSError):
        fd = None  # A redirected Python stream (tests): write through it.
    try:
        if fd is None:
            sys.stdout.writelines(lines)
            sys.stdout.flush()
            return True
        data = memoryview(''.join(lines).encode(sys.stdout.encoding or 'utf-8', errors='replace'))
        owned = os.dup(fd)
        try:
            while data:
                data = data[os.write(owned, data):]
        finally:
            os.close(owned)
        return True
    except OSError:
        return False


def run(argv, *, cwd=None, timeout=900, log=None, tail=20, nested=False, blocked_exit=None, grace=None):
    """nested marks a leaf suite under a coordinator: our runners' BLOCKED code
    means blocked, the leaf is reaped without grace, and cancellation propagates
    so the coordinator stops scheduling work. Top-level calls give coordinators
    grace to clean their own nested sessions.

    blocked_exit names a command's own blocked code (run-check.py's --blocked-exit); it
    matches only a normal exit, never a signal, timeout or wrapper-detected blocker.
    grace overrides the cleanup grace in seconds.
    """
    if blocked_exit is None and nested:
        blocked_exit = check_env.BLOCKED
    if grace is None:
        grace = 0 if nested else 3
    cwd = Path(cwd or os.getcwd()).resolve()
    handle = None
    try:
        command, child_env = check_env.command(argv, cwd)
        if log:
            # A new log is private: it holds whatever the check prints. An existing one keeps its mode.
            handle = os.fdopen(os.open(log, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'wb')
        result = procgroup.run(command, cwd=cwd, env=child_env, timeout=timeout, grace=grace,
                               stdout=handle, stderr=subprocess.STDOUT if handle else None,
                               signals=(signal.SIGINT, signal.SIGTERM, signal.SIGHUP),
                               interrupt=interrupt)
        code = result.returncode if result.returncode >= 0 else 128 - result.returncode
        status = check_env.status(code, blocked_exit if result.returncode >= 0 else None)
        detail = f'exit {code}'
    except (OSError, check_env.Unavailable) as error:
        status, code, detail = 'blocked', check_env.BLOCKED, str(error)
    except subprocess.TimeoutExpired:
        status, code, detail = 'failed', 124, f'timeout after {timeout:g}s'
    except procgroup.CleanupError:
        status, code, detail = 'failed', 1, 'process cleanup failed'
    except Cancelled as error:
        if nested:
            raise
        status, code, detail = 'failed', 128 + error.signum, f'signal {error.signum}'
    finally:
        if handle:
            handle.close()
    # Only display after saving the outcome. A successful tail cannot replace it.
    if handle and tail:
        lines = ()
        try:
            with Path(log).open('r', errors='replace') as saved:
                lines = deque(saved, maxlen=tail)
        except OSError as error:  # The saved output itself is unreadable: no success to vouch for.
            print(f'agent-check: log display unavailable: {error}', file=sys.stderr)
            if code == 0:
                status, code, detail = 'failed', 1, 'cannot read check log'
        if lines and not display(lines):
            print('agent-check: log display interrupted', file=sys.stderr)
    print(f'agent-check: {status} ({detail})', file=sys.stderr)
    return code
