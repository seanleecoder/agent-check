"""Real process/signal probes, with controls and unconditional fixture cleanup."""
import importlib.util
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

LIB = Path(__file__).resolve().parents[1] / 'lib'
sys.path.insert(0, str(LIB))
import procgroup  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
import process_probe  # noqa: E402
from process_probe import alive  # noqa: E402


class Processes(unittest.TestCase):
    module = procgroup
    gone_timeout = 10

    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix='procgroup-test-')
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.addCleanup(self.cleanup_fixtures)

    def cleanup_fixtures(self):
        for path in self.root.glob('*.pid'):
            pid = int(path.read_text())
            if alive(pid):
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def gone(self, pid):
        until = time.monotonic() + self.gone_timeout
        while alive(pid) and time.monotonic() < until:
            time.sleep(.02)
        self.assertFalse(alive(pid), f'fixture {pid} survived cleanup')

    def run_code(self, code, **kwargs):
        return self.module.run([sys.executable, '-B', '-I', '-c', code],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)

    def probe(self, code, timeout=6):
        """Run code in a fresh interpreter with this test's procgroup (mutated or not) importable."""
        header = f'import sys\nsys.path.insert(0, {str(Path(self.module.__file__).parent)!r})\nimport procgroup\n'
        return subprocess.run([sys.executable, '-B', '-I', '-c', header + code],
                              capture_output=True, text=True, timeout=timeout)

    def test_liveness_control(self):
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
        try:
            self.assertTrue(alive(child.pid))
            child.kill()
            self.gone(child.pid)  # Zombies count as stopped, even before wait.
        finally:
            child.kill()
            child.wait()
        self.assertFalse(alive(child.pid))

    @unittest.skipUnless(process_probe.PROC, 'reads /proc, which this platform lacks')
    def test_liveness_when_process_exits_after_stat_is_opened(self):
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
        try:
            self.assertTrue(alive(child.pid))

            def read_after_exit(path):
                with path.open() as stream:
                    child.kill()
                    child.wait()
                    with self.assertRaises(ProcessLookupError):
                        stream.read()  # Control: this exact interleaving produces ESRCH.
                    return stream.read()

            with mock.patch.object(Path, 'read_text', read_after_exit):
                self.assertFalse(alive(child.pid))
        finally:
            child.kill()
            child.wait()

    def test_bytes_text_nonzero_and_redirected_stdout(self):
        for text, payload in ((False, b'hello'), (True, 'hello')):
            with self.subTest(text=text):
                result = self.run_code('import sys; print(sys.stdin.read()); sys.exit(7)',
                                       stdin=subprocess.PIPE, input=payload, text=text, timeout=10)
                self.assertEqual(result.returncode, 7)
                self.assertEqual(result.stdout, 'hello\n' if text else b'hello\n')
        with (self.root / 'stdout').open('w') as output:
            result = self.module.run([sys.executable, '-c', 'print("file output")'],
                                     stdout=output, stderr=subprocess.PIPE, text=True, timeout=10)
            self.assertIsNone(result.stdout)
            self.assertFalse(output.closed)  # The caller owns the redirected file.
        self.assertEqual((self.root / 'stdout').read_text(), 'file output\n')

    def test_success_kills_background_group_members(self):
        path = self.root / 'background.pid'
        code = f'''import subprocess, sys
from pathlib import Path
p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
Path({str(path)!r}).write_text(str(p.pid))
assert p.poll() is None
print('child was running')
'''
        result = self.run_code(code, timeout=10, text=True)
        self.assertEqual(result.stdout, 'child was running\n')
        self.gone(int(path.read_text()))

    def test_timeout_preserves_partial_stderr_and_reaps(self):
        path = self.root / 'leader.pid'
        with self.assertRaises(subprocess.TimeoutExpired) as caught:
            self.run_code(f'import os, sys, time; from pathlib import Path; '
                          f'Path({str(path)!r}).write_text(str(os.getpid())); '
                          'print("partial error", file=sys.stderr, flush=True); time.sleep(30)',
                          text=True, timeout=1.5)
        self.assertIn(b'partial error', caught.exception.stderr)
        self.gone(int(path.read_text()))

    def test_grace_kills_descendant_when_leader_exits_on_term(self):
        path = self.root / 'grace.pid'
        code = f'''import subprocess, sys
from pathlib import Path
p = subprocess.Popen([sys.executable, '-c',
    'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print("ready", flush=True); time.sleep(30)'],
    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
assert p.stdout.readline() == b'ready\\n'
Path({str(path)!r}).write_text(str(p.pid))
'''
        self.run_code(code, timeout=10, grace=.2)
        self.gone(int(path.read_text()))

    def test_escaped_pipe_holder_cannot_hang_timeout_cleanup(self):
        escaped = self.root / 'escaped.pid'
        leader = self.root / 'leader.pid'
        subject = f'''import os, subprocess, sys, time
from pathlib import Path
Path({str(leader)!r}).write_text(str(os.getpid()))
p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], start_new_session=True)
Path({str(escaped)!r}).write_text(str(p.pid))
print('partial stderr', file=sys.stderr, flush=True)
time.sleep(30)
'''
        probe = f'''import subprocess, sys
try:
    procgroup.run([sys.executable, '-c', {subject!r}], stdout=subprocess.PIPE,
                  stderr=subprocess.PIPE, timeout=1)
except subprocess.TimeoutExpired as error:
    assert b'partial stderr' in error.stderr
    print('bounded timeout')
'''
        result = self.probe(probe, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, 'bounded timeout\n')
        self.assertTrue(alive(int(escaped.read_text())))  # Control: it really escaped.
        self.gone(int(leader.read_text()))

    def test_signal_windows_and_handler_restoration(self):
        for position in ('constructor', 'assigned'):
            for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                with self.subTest(position=position, signal=sig):
                    path = self.root / 'signal.pid'
                    code = f'''import os, signal, subprocess, sys
from pathlib import Path
class Interrupted(BaseException): pass
def cancel(signum, frame): raise Interrupted(signal.Signals(signum).name)
sig = {int(sig)}
if sig == signal.SIGHUP:
    signal.signal(sig, signal.SIG_DFL)
before = signal.getsignal(sig)
real = subprocess.Popen
def spawn(*args, **kwargs):
    child = real(*args, **kwargs)
    Path({str(path)!r}).write_text(str(child.pid))
    assert child.poll() is None
    if {position!r} == 'constructor': os.kill(os.getpid(), sig)
    return child
procgroup.subprocess.Popen = spawn
sent = False
def trace(frame, event, arg):
    global sent
    if (event == 'line' and frame.f_code is procgroup.run.__code__
            and frame.f_locals.get('process') is not None and not sent):
        sent = True
        os.kill(os.getpid(), sig)
    return trace
if {position!r} == 'assigned': sys.settrace(trace)
try:
    procgroup.run([sys.executable, '-c', 'import time; time.sleep(30)'],
                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                  signals=(sig,), interrupt=cancel)
except Interrupted as error:
    print(str(error))
finally:
    sys.settrace(None)
assert signal.getsignal(sig) == before
'''
                    result = self.probe(code)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.strip(), signal.Signals(sig).name)
                    self.gone(int(path.read_text()))

    def test_a_terminating_default_signal_kills_the_group_before_the_process_dies(self):
        for sig in (signal.SIGTERM, signal.SIGPIPE):
            with self.subTest(signal=signal.Signals(sig).name):
                path = self.root / f'default-{int(sig)}.pid'
                code = f'''import os, signal, subprocess, sys
from pathlib import Path
signal.signal({int(sig)}, signal.SIG_DFL)
real = subprocess.Popen
def spawn(*args, **kwargs):
    child = real(*args, **kwargs)
    Path({str(path)!r}).write_text(str(child.pid))
    os.kill(os.getpid(), {int(sig)})  # Deferred: Popen has not returned the handle yet.
    return child
procgroup.subprocess.Popen = spawn
procgroup.run([sys.executable, '-c', 'import time; time.sleep(30)'],
              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
              signals=({int(sig)},))
print('survived')
'''
                result = self.probe(code)
                self.assertEqual(result.returncode, -sig, result.stdout + result.stderr)
                self.gone(int(path.read_text()))

    def test_default_termination_survives_an_earlier_cancellation(self):
        for stage in ('spawn', 'cleanup'):
            with self.subTest(stage=stage):
                path = self.root / f'{stage}-two-signals.pid'
                code = f'''import os, signal, subprocess, sys
from pathlib import Path
signal.signal(signal.SIGINT, signal.default_int_handler)
signal.signal(signal.SIGTERM, signal.SIG_DFL)
real = subprocess.Popen
def spawn(*args, **kwargs):
    child = real(*args, **kwargs)
    Path({str(path)!r}).write_text(str(child.pid))
    if {stage!r} == 'spawn':
        os.kill(os.getpid(), signal.SIGINT)
        os.kill(os.getpid(), signal.SIGTERM)
    else:
        waiting, communicate = child.wait, child.communicate
        initial = True
        def cancel_first(*args, **kwargs):
            nonlocal initial
            if initial:
                initial = False
                os.kill(os.getpid(), signal.SIGINT)
            return communicate(*args, **kwargs)
        def terminate_later(*args, **kwargs):
            if kwargs.get('timeout') == .05:
                os.kill(os.getpid(), signal.SIGTERM)
            return waiting(*args, **kwargs)
        child.communicate, child.wait = cancel_first, terminate_later
    return child
procgroup.subprocess.Popen = spawn
procgroup.run([sys.executable, '-c', 'import time; time.sleep(30)'],
              grace=.05, signals=(signal.SIGINT, signal.SIGTERM))
'''
                result = self.probe(code)
                self.assertEqual(result.returncode, -signal.SIGTERM, result.stdout + result.stderr)
                self.gone(int(path.read_text()))

    def test_default_redelivery_handles_a_mask_or_restoration_failure(self):
        for failure in ('masked', 'setter'):
            with self.subTest(failure=failure):
                path = self.root / f'{failure}-default.pid'
                code = f'''import os, signal, subprocess, sys
from pathlib import Path
sig = signal.SIGTERM
signal.signal(sig, signal.SIG_DFL)
spawn_child = subprocess.Popen
def spawn(*args, **kwargs):
    child = spawn_child(*args, **kwargs)
    Path({str(path)!r}).write_text(str(child.pid))
    os.kill(os.getpid(), sig)
    if {failure!r} == 'masked':
        signal.pthread_sigmask(signal.SIG_BLOCK, {{sig}})
    else:
        real_signal = signal.signal
        def refuse(signum, handler):
            if signum == sig and handler == signal.SIG_DFL:
                raise OSError('cannot restore default')
            return real_signal(signum, handler)
        signal.signal = refuse
    return child
procgroup.subprocess.Popen = spawn
procgroup.run([sys.executable, '-c', 'import time; time.sleep(30)'], signals=(sig,))
'''
                result = self.probe(code)
                expected = -signal.SIGTERM if failure == 'masked' else 128 + signal.SIGTERM
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
                self.assertNotIn('_Terminated', result.stderr)
                self.gone(int(path.read_text()))

    def test_a_native_disposition_is_left_untouched(self):
        lookup = signal.getsignal

        def native(sig):
            return None if sig == signal.SIGUSR1 else lookup(sig)

        with mock.patch.object(signal, 'getsignal', side_effect=native), \
                mock.patch.object(signal, 'signal', wraps=signal.signal) as setter:
            result = self.run_code('print("ran")', signals=(signal.SIGUSR1, signal.SIGTERM))
        self.assertEqual(result.stdout, b'ran\n')
        changed = {call.args[0] for call in setter.call_args_list}
        self.assertEqual(changed, {signal.SIGTERM})  # Other requested signals are still managed.

    def test_failed_startup_restores_handlers_and_pending_cancel_wins(self):
        class Interrupted(BaseException):
            pass

        def cancel(sig, frame):
            raise Interrupted()

        before = signal.getsignal(signal.SIGTERM)
        with self.assertRaises(FileNotFoundError):
            self.module.run(['/procgroup/no-such-command'], signals=(signal.SIGTERM,), interrupt=cancel)
        self.assertEqual(signal.getsignal(signal.SIGTERM), before)

        def cancelled_spawn(*args, **kwargs):
            signal.raise_signal(signal.SIGTERM)
            raise FileNotFoundError('launch failed after cancellation')

        with mock.patch.object(self.module.subprocess, 'Popen', side_effect=cancelled_spawn), \
                self.assertRaises(Interrupted):
            self.module.run(['unused'], signals=(signal.SIGTERM,), interrupt=cancel)
        self.assertEqual(signal.getsignal(signal.SIGTERM), before)

    def test_ignored_signals_stay_ignored(self):
        old = signal.signal(signal.SIGTERM, signal.SIG_IGN)
        real = self.module.subprocess.Popen

        def spawn(*args, **kwargs):
            child = real(*args, **kwargs)
            signal.raise_signal(signal.SIGTERM)
            return child

        try:
            with mock.patch.object(self.module.subprocess, 'Popen', side_effect=spawn):
                result = self.run_code('print("ignored")', signals=(signal.SIGTERM,),
                                       interrupt=lambda *args: self.fail('ignored signal was handled'))
            self.assertEqual(result.stdout, b'ignored\n')
            self.assertEqual(signal.getsignal(signal.SIGTERM), signal.SIG_IGN)
        finally:
            signal.signal(signal.SIGTERM, old)

    def test_cancellation_during_handler_restoration(self):
        for kind in ('function', 'partial', 'callable'):
            for primary in ('success', 'failure', 'cancel'):
                with self.subTest(handler=kind, primary=primary):
                    code = f'''from functools import partial
import os, signal, subprocess, sys
class Interrupted(Exception): pass
seen, notices = [], []
def cancel(signum, frame):
    error = Interrupted(signal.Signals(signum).name)
    seen.append(error)
    raise error
class Handler:
    def __call__(self, signum, frame): cancel(signum, frame)
handler = {{'function': cancel, 'partial': partial(cancel), 'callable': Handler()}}[{kind!r}]
signals = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
real_signal = signal.signal
for sig in signals: real_signal(sig, handler)
sent = False
def restore(sig, callback):
    global sent
    if sig == signal.SIGINT and callback is handler and not sent:
        assert signal.getsignal(signal.SIGTERM) is handler
        sent = True
        os.kill(os.getpid(), signal.SIGTERM)
    return real_signal(sig, callback)
signal.signal = restore
real_spawn = subprocess.Popen
def spawn(*args, **kwargs):
    child = real_spawn(*args, **kwargs)
    if {primary!r} != 'success':
        initial, real_communicate = True, child.communicate
        def communicate(*args, **kwargs):
            nonlocal initial
            if initial:
                initial = False
                if {primary!r} == 'cancel': os.kill(os.getpid(), signal.SIGTERM)
                raise ValueError('ordinary failure')
            return real_communicate(*args, **kwargs)
        child.communicate = communicate
    return child
procgroup.subprocess.Popen = spawn
try:
    procgroup.run([sys.executable, '-c', 'pass'], signals=signals,
                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                  on_cleanup_error=notices.append)
except Interrupted as error:
    assert sent, 'restoration injection never ran'
    assert error is seen[0], 'a later cancellation replaced the first'
    assert not notices, 'cancellation was mislabeled as cleanup failure'
    assert not getattr(error, '__notes__', []), 'cancellation acquired a cleanup-failure note'
else:
    raise AssertionError('cancellation did not propagate')
assert all(signal.getsignal(sig) is handler for sig in signals), 'restoration was interrupted'
print('cancelled and restored')
'''
                    result = self.probe(code)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout, 'cancelled and restored\n')

    def test_cleanup_error_and_original_failure_precedence(self):
        error = PermissionError('raw errno must not become a domain diagnostic')
        with mock.patch.object(self.module.os, 'killpg', side_effect=error), \
                self.assertRaises(self.module.CleanupError) as caught:
            self.run_code('pass', timeout=2)
        self.assertEqual(str(caught.exception), 'process cleanup failed')
        # The child has already exited, so denying group signalling leaks no fixture.
        notices = []
        with mock.patch.object(self.module.os, 'killpg', side_effect=error), \
                self.assertRaises(subprocess.TimeoutExpired) as caught:
            self.run_code('pass', timeout=0, on_cleanup_error=notices.append)
        self.assertEqual(len(notices), 1)
        self.assertIsInstance(notices[0], self.module.CleanupError)
        self.assertIn('process cleanup failed', caught.exception.__notes__)

    def test_macos_eperm_for_a_zombie_only_group_is_retried_until_the_group_is_gone(self):
        """macOS refuses killpg with EPERM while a group holds only unreaped zombies."""
        with mock.patch.object(self.module, '_DARWIN', True), mock.patch.object(self.module, 'ZOMBIE_POLL', 0), \
                mock.patch.object(self.module.os, 'killpg',
                                  side_effect=[PermissionError(), PermissionError(), ProcessLookupError()]) as killpg:
            try:
                self.assertEqual(self.run_code('pass').returncode, 0)
            except self.module.CleanupError:
                self.fail('EPERM from a zombie-only group was not retried')
        self.assertEqual(killpg.call_count, 3)
        # A group that keeps refusing holds a live process we may not signal: still a failure.
        with mock.patch.object(self.module, '_DARWIN', True), mock.patch.object(self.module, 'ZOMBIE_POLL', 0), \
                mock.patch.object(self.module, 'ZOMBIE_RETRY', 0.05), \
                mock.patch.object(self.module.os, 'killpg', side_effect=PermissionError()), \
                self.assertRaises(self.module.CleanupError):
            self.run_code('pass')
        # Elsewhere EPERM is never retried.
        with mock.patch.object(self.module, '_DARWIN', False), \
                mock.patch.object(self.module.os, 'killpg',
                                  side_effect=[PermissionError(), ProcessLookupError()]) as killpg, \
                self.assertRaises(self.module.CleanupError):
            self.run_code('pass')
        self.assertEqual(killpg.call_count, 1)

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS answers EPERM for a group of zombies')
    def test_a_child_orphaned_as_a_zombie_does_not_fail_cleanup_on_macos(self):
        """The leader exits without reaping its exited child: launchd reaps it, possibly after
        cleanup starts. Repeated, because the window is short."""
        code = 'import os, time\nif os.fork() == 0:\n    os._exit(0)\ntime.sleep(0.05)\n'
        for attempt in range(20):
            with self.subTest(attempt=attempt):
                self.assertEqual(self.run_code(code, timeout=10, grace=1).returncode, 0)

    def test_diagnostic_interruption_cannot_mask_the_original_timeout(self):
        def broken_diagnostic(error):
            raise KeyboardInterrupt()

        with mock.patch.object(self.module.os, 'killpg', side_effect=PermissionError()), \
                self.assertRaises(subprocess.TimeoutExpired):
            self.run_code('pass', timeout=0, on_cleanup_error=broken_diagnostic)

    def cancellation_in_cleanup(self, stage, sig, primary):
        """Inject a real parent signal at a cleanup operation, without timing races."""
        case = f'{stage}-{int(sig)}-{primary}'
        pidfile, ready = self.root / f'{case}.pid', self.root / f'{case}.ready'
        subject = ("import signal, time; from pathlib import Path; "
                   "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                   f"Path({str(ready)!r}).touch(); time.sleep(30)")
        code = f'''import os, signal, subprocess, sys, time
from pathlib import Path
class Interrupted(Exception): pass
seen, notices = [], []
def interrupt(signum, frame):
    error = Interrupted(signal.Signals(signum).name)
    seen.append(error)
    raise error
real_spawn = subprocess.Popen
initial, sent = True, False
def spawn(*args, **kwargs):
    child = real_spawn(*args, **kwargs)
    Path({str(pidfile)!r}).write_text(str(child.pid))
    deadline = time.monotonic() + 3
    while not Path({str(ready)!r}).exists() and time.monotonic() < deadline:
        time.sleep(.01)
    assert Path({str(ready)!r}).exists(), 'fixture never became ready'
    assert child.poll() is None
    real_wait, real_communicate = child.wait, child.communicate
    def inject(stage):
        global sent
        if stage == {stage!r} and not sent:
            sent = True
            os.kill(os.getpid(), {int(sig)})
    def wait(*args, **kwargs):
        if kwargs.get('timeout') == .05: inject('grace')
        if kwargs.get('timeout') == procgroup.REAP_TIMEOUT: inject('reap')
        return real_wait(*args, **kwargs)
    def communicate(*args, **kwargs):
        global initial
        if initial:
            initial = False
            if {primary!r} == 'cancel': os.kill(os.getpid(), signal.SIGTERM)
            if {primary!r} == 'failure': raise ValueError('ordinary failure')
        if kwargs.get('timeout') == procgroup.DRAIN_TIMEOUT: inject('drain')
        return real_communicate(*args, **kwargs)
    child.wait, child.communicate = wait, communicate
    if {stage!r} == 'between':
        import inspect
        lines, start = inspect.getsourcelines(procgroup._cleanup)
        positions = [start + index for index, line in enumerate(lines) if 'attempt(lambda: _signal_group(process.pid, signal.SIGKILL))' in line]
        assert len(positions) == 1, positions
        def trace(frame, event, arg):
            if frame.f_code is procgroup._cleanup.__code__ and event == 'line' and frame.f_lineno == positions[0]:
                inject('between')
            return trace
        sys.settrace(trace)
    return child
procgroup.subprocess.Popen = spawn
before = {{sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}}
try:
    procgroup.run([sys.executable, '-c', {subject!r}], timeout=.05, grace=.05,
                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                  signals=tuple(before), interrupt=interrupt, on_cleanup_error=notices.append)
except Interrupted as error:
    assert sent, 'cleanup injection never ran'
    assert error is seen[0], 'a later cancellation replaced the first'
    assert len(seen) == (2 if {primary!r} == 'cancel' else 1)
    assert not notices, 'cancellation was mislabeled as cleanup failure'
    assert not getattr(error, '__notes__', []), 'cancellation acquired a cleanup-failure note'
    print('cancelled')
else:
    raise AssertionError('cancellation did not propagate')
assert all(signal.getsignal(sig) == handler for sig, handler in before.items())
'''
        result = self.probe(code)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, 'cancelled\n')
        self.gone(int(pidfile.read_text()))

    def test_cancellation_during_timeout_cleanup_supersedes_timeout(self):
        for stage in ('grace', 'between', 'drain', 'reap'):
            for sig in (signal.SIGTERM, signal.SIGINT):
                with self.subTest(stage=stage, signal=sig):
                    self.cancellation_in_cleanup(stage, sig, 'timeout')

    def test_cleanup_preserves_the_first_cancellation(self):
        for stage in ('grace', 'drain', 'reap'):
            with self.subTest(stage=stage):
                self.cancellation_in_cleanup(stage, signal.SIGINT, 'cancel')

    def test_cleanup_cancellation_supersedes_an_ordinary_failure(self):
        self.cancellation_in_cleanup('grace', signal.SIGTERM, 'failure')

    def test_an_ordinary_cleanup_exception_is_not_cancellation(self):
        with mock.patch.object(self.module.os, 'killpg', side_effect=RuntimeError('cleanup operation failed')), \
                self.assertRaises(self.module.CleanupError):
            self.run_code('pass', timeout=2)

    def test_an_ordinary_restoration_exception_is_not_cancellation(self):
        previous = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
        real_signal = signal.signal

        def restore(sig, handler):
            if sig == signal.SIGINT and handler is previous[sig]:
                raise RuntimeError('restoring handler failed')
            return real_signal(sig, handler)

        try:
            with mock.patch.object(signal, 'signal', restore), \
                    self.assertRaises(self.module.CleanupError) as caught:
                self.run_code('pass', timeout=2, signals=tuple(previous))
            self.assertIsInstance(caught.exception.__cause__, RuntimeError)
        finally:
            for sig, handler in previous.items():
                real_signal(sig, handler)

    def test_delivered_is_false_only_for_ordinary_failures(self):
        python = [sys.executable, '-B', '-I', '-c']
        self.assertTrue(self.module.delivered([*python, 'pass'], timeout=5))  # Control.
        self.assertFalse(self.module.delivered([*python, 'raise SystemExit(3)'], timeout=5))
        self.assertFalse(self.module.delivered([*python, 'import time; time.sleep(30)'], timeout=.2))
        self.assertFalse(self.module.delivered([str(self.root / 'missing')], timeout=5))
        with mock.patch.object(self.module, '_cleanup', return_value=[OSError('cleanup')]):
            self.assertFalse(self.module.delivered([*python, 'pass'], timeout=5))
        with mock.patch.object(self.module.subprocess, 'Popen', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.module.delivered([*python, 'pass'], timeout=5)


class MutationGates(unittest.TestCase):
    def test_failure_probes_reject_removed_guards(self):
        source = Path(procgroup.__file__).read_text()
        changes = [
            ('attempt(lambda: _signal_group(process.pid, signal.SIGKILL))', 'pass',
             'test_success_kills_background_group_members'),
            ('signal.signal(sig, defer)', 'signal.signal(sig, handlers[sig])',
             'test_signal_windows_and_handler_restoration'),
            ('signal.signal(sig, defer)', 'pass',
             'test_signal_windows_and_handler_restoration'),
            ('process.communicate(timeout=DRAIN_TIMEOUT)', 'process.communicate()',
             'test_escaped_pipe_holder_cannot_hang_timeout_cleanup'),
            ('if cancellation is not None and cancellation is not primary:',
             'if primary is None and cancellation is not None:',
             'test_cancellation_during_timeout_cleanup_supersedes_timeout'),
            ('if trace.tb_frame.f_code in codes:', 'if False:',
             'test_cancellation_during_handler_restoration'),
            ('continue  # The signal may have interrupted the setter itself.', 'break',
             'test_cancellation_during_handler_restoration'),
            ('if not _DARWIN or time.monotonic() >= deadline:', 'if True:',
             'test_macos_eperm_for_a_zombie_only_group_is_retried_until_the_group_is_gone')]
        with tempfile.TemporaryDirectory(prefix='procgroup-mutations-') as directory:
            for index, (anchor, replacement, case) in enumerate(changes):
                with self.subTest(guard=anchor):
                    self.assertEqual(source.count(anchor), 1)
                    # Same-size rewrites within one second can reuse stale bytecode.
                    path = Path(directory) / str(index) / 'procgroup.py'
                    path.parent.mkdir()
                    path.write_text(source.replace(anchor, replacement, 1))
                    spec = importlib.util.spec_from_file_location('mutated_procgroup', path)
                    module = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(module)
                    test = Processes(case)
                    test.module, test.gone_timeout = module, .5
                    result = unittest.TestResult()
                    test.run(result)
                    self.assertTrue(result.failures or result.errors, f'guard removal escaped {case}')
                    if case == 'test_escaped_pipe_holder_cannot_hang_timeout_cleanup':
                        self.assertTrue(any('TimeoutExpired' in trace for _, trace in result.errors))
                    else:
                        self.assertTrue(result.failures)
                        self.assertEqual(result.errors, [], 'probe failed for an unrelated reason')


if __name__ == '__main__':
    unittest.main()
