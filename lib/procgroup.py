"""Run a command in its own session, cleaning up its process group on every exit.

Cancellation handlers and domain errors belong to callers. Requested signals are
deferred while Popen acquires the child handle and while the group is cleaned up.
This is a main-thread operation, with no signal masking across fork. Worker threads
may call run without requesting signal handling.

A requested signal left at a terminating default (SIG_DFL, no interrupt) is turned into an
internal cancellation while the child runs, then re-delivered with its default action after
cleanup, so the process still dies of it without orphaning the group.

This attempts group cleanup, not process-tree containment: setsid/setpgid children
escape, and SIGKILL of the parent cannot run cleanup. Cleanup can reap the
leader before the final killpg; an empty group's numeric ID could be reused in
that interval. Avoiding that race needs a separate waitid/I/O design.
"""
from collections import deque
from functools import partial
import os
import signal
import subprocess
import sys
import threading
import time

DRAIN_TIMEOUT = 0.2
REAP_TIMEOUT = 1
# macOS answers EPERM, not ESRCH, while a group holds only unreaped zombies; launchd reaps
# orphans quickly, so the signal is retried this long before EPERM counts as a failure.
ZOMBIE_RETRY = 1
ZOMBIE_POLL = 0.02
_DARWIN = sys.platform == 'darwin'
# Default dispositions that ignore, stop or continue: left alone. Every other default terminates.
NONTERMINATING = {getattr(signal, name) for name in
                  ('SIGCHLD', 'SIGURG', 'SIGWINCH', 'SIGCONT', 'SIGTSTP', 'SIGTTIN', 'SIGTTOU')
                  if hasattr(signal, name)}


class CleanupError(Exception):
    """Cleanup failed, distinct from an OSError starting the command."""

    def __init__(self):
        super().__init__('process cleanup failed')


class _Terminated(BaseException):
    """A deferred terminating default signal, unwinding through cleanup before re-delivery."""


def _die(signum):
    """Re-deliver an observed default termination, or exit with its conventional code."""
    try:
        signal.signal(signum, signal.SIG_DFL)
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signum})
        signal.raise_signal(signum)
    except BaseException:
        pass
    os._exit(128 + signum)


def _signal_group(pgid, signum):
    """killpg, where a group that no longer exists is already clean.

    On macOS a group of zombies only is refused with EPERM until they are reaped, so EPERM
    there is retried until the signal is delivered or the group is gone. A group that
    still refuses after ZOMBIE_RETRY (a live process we may not signal) is a failure, as
    EPERM is everywhere else. So is a zombie whose parent escaped the group and never
    reaps it: escaped descendants are outside group cleanup (see the module docstring)."""
    deadline = time.monotonic() + ZOMBIE_RETRY
    while True:
        try:
            os.killpg(pgid, signum)
            return
        except ProcessLookupError:
            return
        except PermissionError:
            if not _DARWIN or time.monotonic() >= deadline:
                raise
        time.sleep(ZOMBIE_POLL)


def _cleanup(process, grace, drain):
    errors = []

    def attempt(action, ignore=()):
        try:
            action()
        except ignore:
            pass
        except BaseException as error:
            errors.append(error)

    if grace:
        attempt(lambda: _signal_group(process.pid, signal.SIGTERM))
        attempt(lambda: process.wait(timeout=grace), (subprocess.TimeoutExpired,))
    # Always signal the group, even if the leader has already exited.
    attempt(lambda: _signal_group(process.pid, signal.SIGKILL))
    if drain:
        # An escaped descendant can retain a pipe. Never drain without a deadline.
        attempt(lambda: process.communicate(timeout=DRAIN_TIMEOUT), (subprocess.TimeoutExpired,))
    for pipe in (process.stdin, process.stdout, process.stderr):
        if pipe is not None:
            attempt(pipe.close)
    attempt(lambda: process.wait(timeout=REAP_TIMEOUT))
    return errors


def _handler_code(handler):
    """The Python frame of an original handler, which may already be restored."""
    while isinstance(handler, partial):
        handler = handler.func
    return (getattr(handler, '__code__', None)
            or getattr(getattr(handler, '__call__', None), '__code__', None))


def run(argv, *, input=None, timeout=None, grace=0, signals=(), interrupt=None,
        on_cleanup_error=None, **popen):
    """CompletedProcess; nonzero exits are results, timeouts remain TimeoutExpired.

    input implies stdin=PIPE unless stdin is given, as with subprocess.run.
    signals requests temporary handling on the main thread. interrupt, when given,
    is the caller's handler; otherwise the existing handlers stay in force.
    Ignored signals and dispositions Python cannot restore stay in force.

    Cancellation supersedes an ordinary failure, including a timeout in cleanup.
    An earlier ordinary cancellation wins over a later one. An observed default
    termination is still delivered after cleanup. Cleanup errors add a fixed note
    to that outcome and call on_cleanup_error with CleanupError (never raw errno
    text). With no earlier outcome they raise CleanupError, chained to its cause.
    """
    if signals and threading.current_thread() is not threading.main_thread():
        raise ValueError('process signal handling requires the main thread')
    if input is not None:
        popen.setdefault('stdin', subprocess.PIPE)
    process, primary = None, None
    previous, handlers, terminating = {}, {}, set()
    pending, errors, cancellations = deque(), [], []
    running, termination = False, None

    def defer(signum, frame):
        pending.append((signum, frame))
        if running:
            resume_signals()

    def drain_pending():
        nonlocal termination
        while pending:
            signum, frame = pending.popleft()
            try:
                if signum in terminating:
                    if termination is None:
                        termination = signum
                    raise _Terminated()
                handlers[signum](signum, frame)
            except BaseException as error:
                cancellations.append(error)

    def is_cancellation(error):
        if (isinstance(error, (KeyboardInterrupt, SystemExit))
                or any(error is caught for caught in cancellations)):
            return True
        # An already restored handler bypasses the recorder. Its traceback
        # still identifies the source without guessing the exception's type.
        codes = {_handler_code(handler) for handler in previous.values()}
        trace = getattr(error, '__traceback__', None)
        while trace is not None:
            if trace.tb_frame.f_code in codes:
                return True
            trace = trace.tb_next
        return False

    def resume_signals():
        nonlocal running
        before = len(cancellations)
        while True:
            running = False
            drain_pending()
            if len(cancellations) != before:
                raise cancellations[before]
            running = True
            if not pending:
                return

    try:
        for sig in signals:
            original = signal.getsignal(sig)
            if original in (None, signal.SIG_IGN):
                continue
            handler = interrupt if interrupt is not None else original
            if handler == signal.SIG_DFL:
                if sig in NONTERMINATING:
                    continue
                terminating.add(sig)
            handlers[sig] = handler
            previous[sig] = original
            signal.signal(sig, defer)
        process = subprocess.Popen(argv, start_new_session=True, **popen)
        resume_signals()
        out, err = process.communicate(input, timeout=timeout)
        return subprocess.CompletedProcess(argv, process.returncode, out, err)
    except BaseException as error:
        primary = error
        raise
    finally:
        try:
            try:
                running = False
            except BaseException as error:
                # A callback may have interrupted the switch. The recorder suspends
                # delivery before calling it, so cleanup can still proceed.
                running = False
                if not is_cancellation(error):
                    errors.append(error)
                elif not any(error is caught for caught in cancellations):
                    cancellations.append(error)
            if process is not None:
                errors.extend(_cleanup(process, grace, drain=primary is not None or bool(cancellations)))
        finally:
            drain_pending()
            for sig, handler in previous.items():
                while True:
                    try:
                        signal.signal(sig, handler)
                    except BaseException as error:
                        if is_cancellation(error):
                            drain_pending()
                            cancellations.append(error)
                            continue  # The signal may have interrupted the setter itself.
                        errors.append(error)
                    break
            drain_pending()
        # Caller cancellation exceptions need not inherit BaseException directly
        # (some callers use Exception). Track their source, not a guess at their type.
        cancellation = next((error for error in (primary, *cancellations, *errors) if is_cancellation(error)), None)
        errors = [error for error in errors if not is_cancellation(error)]
        outcome = cancellation if cancellation is not None else primary
        if errors:
            failure = CleanupError()
            if outcome is None:
                raise failure from errors[0]
            outcome.add_note(str(failure))
            if on_cleanup_error is not None:
                try:
                    on_cleanup_error(failure)
                except BaseException:
                    # A diagnostic sink cannot replace the original outcome.
                    pass
        if termination is not None:
            _die(termination)
        if cancellation is not None and cancellation is not primary:
            raise cancellation from None


def delivered(argv, *, timeout, **options):
    """True when argv exits 0 in time, its output discarded. Failing to start, time
    out or clean up is not delivered; cancellation from requested signals propagates."""
    try:
        return run(argv, timeout=timeout, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, **options).returncode == 0
    except (OSError, subprocess.TimeoutExpired, CleanupError):
        return False
