"""Exercise real check entrypoints with success, failure, and empty collections."""
import argparse
import contextlib
import errno
import fcntl
import gc
import importlib.util
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
import weakref

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
import check_env  # noqa: E402
import harness_config  # noqa: E402


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, ROOT / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


installer = load('checks_installer', 'install-checks.py')
RUN = ROOT / 'run-check.py'


def copy_runtime(root):
    """A disposable checkout with the actual check entrypoints and their support library."""
    root.mkdir(parents=True, exist_ok=True)
    for name in ('run-check.py', 'check-unittest.py', 'run-check.sh', 'install-checks.py',
                 'check-guidance.md.in'):
        shutil.copy2(ROOT / name, root / name)
    shutil.copytree(ROOT / 'lib', root / 'lib', dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns('__pycache__'))


sys.path.insert(0, str(Path(__file__).resolve().parent))
from process_probe import alive, identity, parent, running, state  # noqa: E402


class ParallelRunner(unittest.TestCase):
    """--jobs N: class units by default, explicit splitting only, and a reconciled inventory."""
    check_parallel_split = True  # Independent, slow methods: schedule each on its own.

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='parallel checks ')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.tests = self.root / 'tests'
        self.tests.mkdir()

    def run_tests(self, *args, jobs=4, startup=()):
        # The duration hints for this fixture's suite go away with the fixture.
        return subprocess.run([sys.executable, '-B', *startup, str(ROOT / 'check-unittest.py'), str(self.tests),
                               '--jobs', str(jobs), *args], cwd=self.root, text=True, capture_output=True,
                              timeout=60, env={**os.environ, 'TMPDIR': str(self.root),
                                               'XDG_CACHE_HOME': str(self.root / 'cache')})

    def test_parallel_workers_inherit_python_startup_options(self):
        (self.tests / 'test_flags.py').write_text(
            'import sys, unittest, warnings\n'
            'class Flags(unittest.TestCase):\n'
            ' def test_warning(self): warnings.warn("FLAG_PROBE_WARNING")\n'
            ' def test_options(self):\n'
            '  self.assertTrue(sys.flags.isolated)\n'
            '  self.assertEqual(sys.flags.optimize, 1)\n'
            '  self.assertEqual(sys._xoptions.get("agent_check_probe"), "kept")\n')
        for jobs in (1, 2):
            for warning, expected in ((('-W', 'error'), 1), (('-Wdefault',), 0)):
                with self.subTest(jobs=jobs, warning=warning):
                    startup = ('-OIB', '-Xagent_check_probe=kept', *warning, '--')
                    result = self.run_tests(jobs=jobs, startup=startup)
                    self.assertEqual(result.returncode, expected, result.stderr)
                    self.assertIn('FLAG_PROBE_WARNING', result.stderr)
                    self.assertNotIn('FAIL: test_options', result.stderr)

    def test_unwritable_worker_scratch_is_blocked(self):
        (self.tests / 'test_ok.py').write_text(
            'import unittest\nclass Test(unittest.TestCase):\n def test_ok(self): pass\n')
        scratch = self.root / 'scratch'
        scratch.mkdir()
        self.assertEqual(self.run_tests('--scratch', str(scratch)).returncode, 0)
        scratch.chmod(0o500)
        try:
            if os.access(scratch, os.W_OK):
                self.skipTest('the current user can create files in a read-only directory')
            result = self.run_tests('--scratch', str(scratch))
            self.assertEqual(result.returncode, 125, result.stderr)
            self.assertIn('blocked: scratch directory unusable', result.stderr)
            self.assertIn(str(scratch), result.stderr)
            self.assertNotIn('Traceback', result.stderr)
        finally:
            scratch.chmod(0o700)

    def test_module_fixtures_keep_their_classes_in_one_unit(self):
        log = self.root / 'setup.log'
        (self.tests / 'test_module.py').write_text(
            'import unittest\n'
            f'def setUpModule():\n with open({str(log)!r}, "a") as f: f.write("setup\\n")\n'
            'class A(unittest.TestCase):\n def test_a(self): pass\n'
            'class B(unittest.TestCase):\n def test_b(self): pass\n')
        (self.tests / 'test_plain.py').write_text(
            'import unittest\nclass C(unittest.TestCase):\n def test_c(self): pass\n'
            'class D(unittest.TestCase):\n def test_d(self): pass\n')
        for jobs in (1, 2):
            with self.subTest(jobs=jobs):
                log.unlink(missing_ok=True)
                result = self.run_tests(jobs=jobs)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(log.read_text(), 'setup\n')  # Once, as serially.
        self.assertIn('4 tests in 3 units', result.stderr)  # test_plain's classes still split.

    def test_fixture_blocked_by_a_declared_missing_dependency_stays_blocked(self):
        for fixture, source in {
                'setUpClass': 'class T(unittest.TestCase):\n'
                              ' @classmethod\n def setUpClass(cls): import absent_check_dependency\n',
                'setUpModule': 'def setUpModule(): import absent_check_dependency\n'
                               'class T(unittest.TestCase):\n'}.items():
            with self.subTest(fixture=fixture):
                (self.tests / 'test_dep.py').write_text(f'import unittest\n{source} def test_a(self): pass\n')
                (self.tests / 'test_ok.py').write_text(
                    'import unittest\nclass U(unittest.TestCase):\n def test_ok(self): pass\n')
                for jobs in (1, 2):
                    result = self.run_tests('--require', 'absent_check_dependency', jobs=jobs)
                    self.assertEqual(result.returncode, 125, result.stderr)
                    self.assertNotIn('never ran', result.stderr)
                undeclared = self.run_tests(jobs=2)  # Positive control: undeclared, it fails.
                self.assertEqual(undeclared.returncode, 1, undeclared.stderr)

    def test_class_fixtures_keep_one_lifecycle_and_splitting_needs_explicit_opt_in(self):
        log = self.root / 'setup.log'
        (self.tests / 'test_fixtures.py').write_text(
            'import unittest\nfrom pathlib import Path\n'
            'class Shared(unittest.TestCase):\n'
            ' @classmethod\n def setUpClass(cls):\n'
            f'  with open({str(log)!r}, "a") as f: f.write("setup\\n")\n'
            '  cls.resource = object()\n'
            ' def test_a(self): self.assertIsNotNone(self.resource)\n'
            ' def test_b(self): self.assertIsNotNone(self.resource)\n'
            'class Split(unittest.TestCase):\n check_parallel_split = True\n'
            ' def test_c(self): pass\n def test_d(self): pass\n')
        result = self.run_tests()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('4 tests in 3 units', result.stderr)
        self.assertEqual(log.read_text(), 'setup\n')  # Shared stayed one unit: one lifecycle.
        self.assertIn('Ran 4 tests', result.stderr)

    def test_fixture_skips_are_reconciled_and_fixture_errors_fail(self):
        for body, expected in [('raise unittest.SkipTest("opt-in")', 0), ('raise RuntimeError("fixture")', 1)]:
            with self.subTest(body=body):
                (self.tests / 'test_fixture.py').write_text(
                    'import unittest\nclass T(unittest.TestCase):\n'
                    f' @classmethod\n def setUpClass(cls): {body}\n'
                    ' def test_a(self): pass\n def test_b(self): pass\n'
                    'class U(unittest.TestCase):\n def test_ok(self): pass\n')
                result = self.run_tests()
                self.assertEqual(result.returncode, expected, result.stderr)
                self.assertNotIn('never ran', result.stderr)

    def test_a_worker_that_dies_without_a_result_fails(self):
        for label, body in [('silent exit 0', 'os._exit(0)'), ('killed', 'os.kill(os.getpid(), signal.SIGKILL)')]:
            with self.subTest(label):
                (self.tests / 'test_dies.py').write_text(
                    'import os, signal, unittest\n'
                    f'class T(unittest.TestCase):\n def test_dies(self): {body}\n'
                    'class U(unittest.TestCase):\n def test_ok(self): pass\n')
                result = self.run_tests()
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn('test_dies.T: worker exited', result.stderr)
                self.assertIn('FAILED', result.stderr)

    def test_a_worker_that_dies_hard_keeps_the_progress_it_reported(self):
        (self.tests / 'test_dies.py').write_text(
            'import os, unittest\nclass T(unittest.TestCase):\n'
            ' def test_a(self): pass\n def test_b(self): os._exit(7)\n')
        (self.tests / 'test_ok.py').write_text('import unittest\nclass U(unittest.TestCase):\n def test_ok(self): pass\n')
        result = self.run_tests(jobs=2)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('.check-unittest: [', result.stderr)  # test_a's dot, written before the worker died.
        self.assertIn('test_dies.T: worker exited 7', result.stderr)
        self.assertEqual(result.stderr.count('\nRan '), 1, 'only the parent prints a summary')
        self.assertNotRegex(result.stderr, r'(?m)^OK\b')

    def test_worker_scratch_goes_under_the_given_directory(self):
        scratch = self.root / 'owned'
        scratch.mkdir()
        seen = self.root / 'seen'
        (self.tests / 'test_where.py').write_text(
            'import sys, unittest\nfrom pathlib import Path\nclass T(unittest.TestCase):\n def test_a(self):\n'
            f'  Path({str(seen)!r}).write_text(str(Path(sys.argv[sys.argv.index("--unit") + 1]).parent.parent))\n')
        self.write_units(1)
        result = self.run_tests('--scratch', str(scratch), jobs=2)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(seen.read_text(), str(scratch))
        self.assertEqual(list(scratch.iterdir()), [], 'the runner still removes its own directory')

    def test_signals_the_caller_ignored_stay_ignored(self):
        (self.tests / 'test_hangup.py').write_text(
            'import os, signal, unittest\nclass T(unittest.TestCase):\n def test_a(self):\n'
            '  os.kill(os.getppid(), signal.SIGHUP)  # The parallel parent, as a terminal hangup would.\n'
            '  os.kill(os.getpid(), signal.SIGHUP)  # This worker inherited the ignored disposition.\n')
        self.write_units(1)
        runner, suite, args = self.in_process()
        before = signal.signal(signal.SIGHUP, signal.SIG_IGN)
        self.addCleanup(signal.signal, signal.SIGHUP, before)
        self.assertEqual(runner.run_parallel(self.tests, suite, args, 2), 0)
        self.assertIs(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)

    def test_a_missing_scratch_directory_is_blocked(self):
        self.write_units(2)
        result = self.run_tests('--scratch', str(self.root / 'absent'), jobs=2)
        self.assertEqual(result.returncode, 125, result.stderr)
        self.assertIn('blocked: scratch directory missing', result.stderr)
        self.assertNotIn('Traceback', result.stderr)

    def test_a_cancel_still_shows_failures_from_workers_not_yet_reaped(self):
        (self.tests / 'test_bad.py').write_text(
            'import unittest\nclass Bad(unittest.TestCase):\n def test_bad(self): self.fail("PLANTED_TRACE")\n')
        (self.tests / 'test_slow.py').write_text(
            'import time, unittest\nclass Slow(unittest.TestCase):\n def test_slow(self): time.sleep(30)\n')
        runner, suite, args = self.in_process()
        started, real, real_sleep, fired = [], subprocess.Popen, time.sleep, []

        def popen(command, **kwargs):
            process = real(command, **kwargs)
            if '--unit' in command:  # A worker; anything else (ps on macOS) passes through.
                started.append((Path(command[command.index('--unit') + 1]).read_text(), process))
            return process

        def sleep(seconds):  # The failing worker exits, then a signal arrives before it is reaped.
            if fired:  # Later sleeps, including subprocess.wait's inside stop(), are real.
                return real_sleep(seconds)
            fired.append(True)
            bad = next(process for unit, process in started if 'test_bad' in unit)
            deadline = time.monotonic() + 20
            while (state(bad.pid) or 'Z')[0] != 'Z' and time.monotonic() < deadline:  # Exited, unreaped.
                real_sleep(.01)
            self.assertEqual(state(bad.pid)[0], 'Z')
            os.kill(os.getpid(), signal.SIGTERM)

        with mock.patch.object(runner.subprocess, 'Popen', popen), mock.patch.object(runner.time, 'sleep', sleep):
            self.assertEqual(runner.run_parallel(self.tests, suite, args, 2), 128 + signal.SIGTERM)
        self.assertIn('PLANTED_TRACE', sys.stderr.getvalue())
        self.assertIn('test_bad.Bad: not reconciled (cancelled)', sys.stderr.getvalue())

    def test_a_worker_that_cannot_start_is_blocked_unless_a_failure_was_seen(self):
        (self.tests / 'test_a_bad.py').write_text(
            'import unittest\nclass Bad(unittest.TestCase):\n def test_bad(self): self.fail("planted")\n')
        self.write_units(1)
        hints = {'test_a_bad.Bad': 10, 'test_unit0.T0': 1}  # One worker: the failing unit runs first.
        for label, expected in [('fork', 'blocked'), ('disk', 'blocked'), ('after a failure', 'failed')]:
            with self.subTest(label):
                runner, suite, args = self.in_process()
                real_popen, real_write = subprocess.Popen, Path.write_text

                def popen(command, **kwargs):
                    unit = Path(command[command.index('--unit') + 1]).read_text()
                    if label == 'fork' or (label == 'after a failure' and 'test_bad' not in unit):
                        raise OSError(errno.EAGAIN, 'Resource temporarily unavailable')
                    return real_popen(command, **kwargs)

                def write_text(path, *a, **kw):
                    if label == 'disk' and path.suffix == '.unit':
                        raise OSError(errno.ENOSPC, 'No space left on device')
                    return real_write(path, *a, **kw)

                with mock.patch.object(runner.subprocess, 'Popen', popen), \
                        mock.patch.object(Path, 'write_text', write_text), \
                        mock.patch.object(runner, 'read_hints', lambda path: hints):
                    code = runner.run_parallel(self.tests, suite, args, 1)
                stderr = sys.stderr.getvalue()
                self.assertEqual(code, runner.BLOCKED if expected == 'blocked' else 1, stderr)
                self.assertIn('could not start a worker', stderr)
                if expected == 'failed':
                    self.assertIn('planted', stderr)  # The observed failure was reported, and wins.

    def test_a_worker_missing_its_directory_reports_blocked(self):
        runner, _, _ = self.in_process()
        report, unit = self.root / 'report.json', self.root / 'unit.json'
        unit.write_text('[]')
        code = runner.main([str(self.root / 'gone'), '--unit', str(unit), '--report', str(report)])
        self.assertEqual(code, runner.BLOCKED)
        self.assertEqual(json.loads(report.read_text()), {'blocked': f'unittest directory missing: {self.root / "gone"}'})

    def test_a_blocked_parallel_run_still_names_missing_dependencies(self):
        self.write_units(2)
        runner, _, _ = self.in_process()
        with mock.patch.object(runner, 'run_parallel', lambda *a: runner.BLOCKED):
            code = runner.main([str(self.tests), '--jobs', '2', '--require', 'absent_check_dependency'])
        self.assertEqual(code, runner.BLOCKED)
        self.assertIn('mandatory test dependencies missing: absent_check_dependency', sys.stderr.getvalue())

    def write_units(self, count=2):
        for index in range(count):
            (self.tests / f'test_unit{index}.py').write_text(
                f'import unittest\nclass T{index}(unittest.TestCase):\n def test_ok(self): pass\n')

    def in_process(self):
        """run_parallel in this process: (runner, the discovered suite, its args)."""
        modules, path = set(sys.modules), list(sys.path)
        self.addCleanup(lambda: [sys.modules.pop(name) for name in set(sys.modules) - modules])
        self.addCleanup(lambda: sys.path.__setitem__(slice(None), path))  # Discovery and the runner add entries.
        runner = load('checks_unittest_parallel', 'check-unittest.py')
        suite = runner.Loader(set()).discover(str(self.tests))
        args = argparse.Namespace(require=[], durations=None, scratch=None)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.dict(os.environ, {'XDG_CACHE_HOME': str(self.root / 'cache')}))
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        return runner, suite, args

    def test_duration_hints_round_trip_in_a_private_cache(self):
        runner, _, _ = self.in_process()
        runner.write_hints(self.tests, {'unit': 2.5})
        self.assertEqual(runner.read_hints(self.tests), {'unit': 2.5})
        store = self.root / 'cache/agent-check/durations'
        self.assertEqual(stat.S_IMODE(store.stat().st_mode) & 0o077, 0)
        [saved] = store.iterdir()  # No temporary file is left beside it.
        self.assertEqual(saved.name, runner.hint_name(self.tests))
        self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o600)

    def test_duration_hints_refuse_shared_or_redirected_locations(self):
        """A planted directory, link or entry is never written through; the run goes on without hints."""
        runner, _, _ = self.in_process()
        sentinel_dir = self.root / 'victim'
        sentinel_dir.mkdir()
        sentinel = sentinel_dir / 'precious'
        sentinel.write_text('KEEP')
        cache = self.root / 'cache'
        scenarios = {
            'shared base': lambda: (cache.mkdir(), cache.chmod(0o777)),
            'shared store': lambda: ((cache / 'agent-check/durations').mkdir(parents=True),
                                     (cache / 'agent-check/durations').chmod(0o777)),
            'base links to a shared directory': lambda: (sentinel_dir.chmod(0o777),
                                                         cache.symlink_to(sentinel_dir)),
            'store is a link': lambda: ((cache / 'agent-check').mkdir(parents=True),
                                        (cache / 'agent-check/durations').symlink_to(sentinel_dir)),
            'base is a file': lambda: cache.write_text('not a directory'),
        }
        for name, plant in scenarios.items():
            with self.subTest(name):
                plant()
                try:
                    self.assertIsNone(runner.hint_store())
                    runner.write_hints(self.tests, {'unit': 1.0})
                    self.assertEqual(runner.read_hints(self.tests), {})
                    self.assertEqual(sorted(p.name for p in sentinel_dir.iterdir()), ['precious'])
                    self.assertEqual(sentinel.read_text(), 'KEEP')
                finally:
                    sentinel_dir.chmod(0o700)
                    if cache.is_symlink() or cache.is_file():
                        cache.unlink()
                    elif cache.exists():
                        cache.chmod(0o700)
                        shutil.rmtree(cache)
        # The hint entry itself planted as a link: replaced, never followed.
        store = cache / 'agent-check/durations'
        store.mkdir(parents=True)
        (store / runner.hint_name(self.tests)).symlink_to(sentinel)
        self.assertEqual(runner.read_hints(self.tests), {})
        runner.write_hints(self.tests, {'unit': 1.0})
        self.assertEqual(sentinel.read_text(), 'KEEP')
        self.assertEqual(runner.read_hints(self.tests), {'unit': 1.0})

    def test_a_run_without_a_usable_hint_cache_still_passes(self):
        self.write_units()
        (self.root / 'cache').write_text('not a directory')
        result = self.run_tests()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Ran 2 tests', result.stderr)

    def test_a_malformed_worker_report_is_a_missing_result(self):
        (self.tests / 'test_bad.py').write_text(
            'import atexit, sys, unittest\nclass T(unittest.TestCase):\n def test_a(self):\n'
            '  report = sys.argv[sys.argv.index("--report") + 1]\n'
            '  atexit.register(lambda: open(report, "w").write("{}"))\n')
        self.write_units(1)
        result = self.run_tests(jobs=2)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('test_bad.T: worker exited 0 without a result', result.stderr)
        self.assertNotIn('Traceback', result.stderr)

    def test_an_exception_in_the_scheduling_loop_stops_started_workers(self):
        """An escaping exception, or a launch OSError reported as blocked: either way no worker survives."""
        self.write_units(2)
        for error in (RuntimeError('unexpected'), OSError(errno.EAGAIN, 'Resource temporarily unavailable')):
            with self.subTest(type(error).__name__):
                runner, suite, args = self.in_process()
                started, real = [], subprocess.Popen

                def popen(*_, **__):
                    if started:
                        raise error
                    started.append(real([sys.executable, '-c', 'import time; time.sleep(60)']))
                    return started[0]

                before = signal.getsignal(signal.SIGTERM)
                try:
                    with mock.patch.object(runner.subprocess, 'Popen', popen):
                        if isinstance(error, OSError):
                            self.assertEqual(runner.run_parallel(self.tests, suite, args, 2), runner.BLOCKED)
                        else:
                            with self.assertRaises(RuntimeError):
                                runner.run_parallel(self.tests, suite, args, 2)
                    self.assertIsNotNone(started[0].poll(), 'a started worker survived the exception')
                    self.assertIs(signal.getsignal(signal.SIGTERM), before)
                finally:
                    for process in started:
                        if process.poll() is None:
                            process.kill()
                        process.wait()

    def test_a_signal_after_the_last_cancellation_check_still_cancels(self):
        self.write_units(2)
        runner, suite, args = self.in_process()
        real = shutil.rmtree

        def rmtree(*a, **kw):  # The finally block, after the loop's last check, before the restore.
            os.kill(os.getpid(), signal.SIGTERM)
            return real(*a, **kw)

        with mock.patch.object(runner.shutil, 'rmtree', rmtree):
            self.assertEqual(runner.run_parallel(self.tests, suite, args, 2), 128 + signal.SIGTERM)

    def test_a_worker_blocked_in_rediscovery_keeps_the_run_blocked(self):
        self.write_units(2)
        runner, suite, args = self.in_process()
        report, unit = self.root / 'report.json', self.root / 'unit.json'
        unit.write_text('[]')
        with mock.patch.object(runner.Loader, 'discover', side_effect=PermissionError(13, 'denied')):
            self.assertEqual(runner.main([str(self.tests), '--unit', str(unit), '--report', str(report)]),
                             runner.BLOCKED)
        self.assertEqual(set(json.loads(report.read_text())), {'blocked'})
        real = subprocess.Popen
        blocked = 'import json, sys; open(sys.argv[1], "w").write(json.dumps({"blocked": "x"})); sys.exit(125)'

        def popen(command, **kwargs):  # The second unit's worker reports blocked rediscovery.
            if 'test_unit1' in Path(command[command.index('--unit') + 1]).read_text():
                command = [sys.executable, '-c', blocked, command[command.index('--report') + 1]]
            return real(command, **kwargs)

        with mock.patch.object(runner.subprocess, 'Popen', popen):
            self.assertEqual(runner.run_parallel(self.tests, suite, args, 2), runner.BLOCKED)

    def test_a_test_exiting_125_is_a_failure_not_blocked(self):
        (self.tests / 'test_exit.py').write_text(
            'import os, unittest\nclass T(unittest.TestCase):\n def test_a(self): os._exit(125)\n')
        self.write_units(1)
        result = self.run_tests(jobs=2)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('test_exit.T: worker exited 125 without a result', result.stderr)

    def test_custom_suites_from_load_tests_keep_their_arguments_and_state(self):
        (self.tests / 'test_custom.py').write_text(
            'import unittest\n'
            'class Suite(unittest.TestSuite):\n'
            ' def __init__(self, tests, resource):\n'  # A required argument, used again in run().
            '  super().__init__(tests); self.resource = resource\n'
            ' def run(self, result, debug=False):\n'
            '  assert self.resource == "ready", "suite state lost"\n'
            '  return super().run(result, debug)\n'
            'class T(unittest.TestCase):\n def test_a(self): pass\n'
            'class U(unittest.TestCase):\n def test_b(self): pass\n'
            'def load_tests(loader, tests, pattern): return Suite(tests, "ready")\n')
        for jobs in (1, 2):
            with self.subTest(jobs=jobs):
                result = self.run_tests(jobs=jobs)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('Ran 2 tests', result.stderr)

    def test_a_skipped_module_fixture_covers_nested_classes_added_by_load_tests(self):
        (self.tests / 'test_nested.py').write_text(
            'import unittest\n'
            'def setUpModule(): raise unittest.SkipTest("opt-in")\n'
            'class Outer:\n class Inner(unittest.TestCase):\n  def test_a(self): pass\n'
            'class Flat(unittest.TestCase):\n def test_b(self): pass\n'
            'def load_tests(loader, tests, pattern):\n'
            ' tests.addTests(loader.loadTestsFromTestCase(Outer.Inner)); return tests\n')
        for jobs in (1, 2):
            with self.subTest(jobs=jobs):
                result = self.run_tests(jobs=jobs)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn('never ran', result.stderr)
        self.assertIn('2 tests in 1 units', result.stderr)  # Both classes really were scheduled.

    def test_tests_in_different_units_sharing_an_id_both_run(self):
        (self.tests / 'test_shared.py').write_text(
            'import unittest\nclass Base(unittest.TestCase):\n def id(self): return "shared.label"\n'
            'class A(Base):\n def test_x(self): pass\n'
            'class B(Base):\n def test_x(self): self.fail("SECOND_CLASS_RAN")\n')
        result = self.run_tests(jobs=2)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('SECOND_CLASS_RAN', result.stderr)

    def test_a_timeout_leaves_the_coordinator_time_to_remove_its_scratch(self):
        ready, scratch = self.root / 'ready', self.root / 'scratch'
        scratch.mkdir()
        (self.tests / 'test_stubborn.py').write_text(
            'import os, signal, time, unittest\nfrom pathlib import Path\n'
            'class T(unittest.TestCase):\n def test_a(self):\n'
            '  signal.signal(signal.SIGTERM, signal.SIG_IGN)\n'
            f'  Path({str(ready)!r}).write_text(str(os.getpid()))\n  time.sleep(30)\n'
            'class U(unittest.TestCase):\n def test_b(self): pass\n')
        result = subprocess.run(
            [sys.executable, '-B', str(RUN), '--timeout', '8', '--', sys.executable, '-B',
             str(ROOT / 'check-unittest.py'), str(self.tests), '--jobs', '2', '--scratch', str(scratch)],
            cwd=self.root, text=True, capture_output=True, timeout=60, env={**os.environ, 'TMPDIR': str(self.root)})
        self.assertEqual(result.returncode, 124, result.stderr)
        # Control: the worker was running, ignoring SIGTERM, before the timeout fired.
        self.assertTrue(ready.exists(), result.stderr)
        worker = int(ready.read_text())
        until = time.monotonic() + 10
        while alive(worker) and time.monotonic() < until:
            time.sleep(.05)
        self.assertFalse(alive(worker))
        self.assertEqual(list(scratch.glob('check-unittest-*')), [])

    def test_unknown_or_nonpositive_jobs_are_rejected(self):
        (self.tests / 'test_ok.py').write_text('import unittest\nclass T(unittest.TestCase):\n def test_ok(self): pass\n')
        self.assertEqual(self.run_tests(jobs=0).returncode, 2)

    def test_cancellation_reaps_workers_and_their_children_and_stops_scheduling(self):
        ready, later = self.root / 'ready', self.root / 'later'
        ready.mkdir()
        sleeper = ('import json, os, signal, subprocess, sys, time, unittest\nfrom pathlib import Path\n'
                   f'sys.path.insert(0, {str(Path(__file__).resolve().parent)!r})\n'
                   'from process_probe import identity\n'
                   'class {name}(unittest.TestCase):\n def test_sleep(self):\n'
                   '  signal.signal(signal.SIGTERM, signal.SIG_IGN)\n'
                   '  child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])\n'
                   '  ids = [identity(os.getpid()), identity(child.pid)]\n'
                   f'  target = Path({str(ready)!r}) / "{{name}}.json"\n'
                   '  target.with_suffix(".tmp").write_text(json.dumps(ids))\n'
                   '  target.with_suffix(".tmp").replace(target)\n'
                   '  time.sleep(60)\n')
        for name in ('A', 'B'):
            (self.tests / f'test_{name.lower()}.py').write_text(sleeper.replace('{name}', name))
        (self.tests / 'test_z.py').write_text(
            'import unittest\nfrom pathlib import Path\nclass Z(unittest.TestCase):\n'
            f' def test_later(self): Path({str(later)!r}).touch()\n')
        # direct: no agent-check wrapper to reap the group, so the coordinator itself must stop its
        # workers (they ignore SIGTERM, so this needs the kill fallback). Their own children are
        # only reaped by the wrapper's process-group cleanup, the canonical invocation.
        for mode in ('wrapper', 'coordinator', 'direct'):
            with self.subTest(mode=mode):
                for stale in ready.iterdir():
                    stale.unlink()
                later.unlink(missing_ok=True)
                identities = []
                wrapper = [] if mode == 'direct' else [sys.executable, '-B', str(RUN), '--timeout', '60', '--']
                process = subprocess.Popen(
                    [*wrapper, sys.executable, '-B', str(ROOT / 'check-unittest.py'), str(self.tests),
                     '--jobs', '2'], cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                    start_new_session=mode == 'direct')
                try:
                    deadline = time.monotonic() + 20
                    while len(list(ready.glob('*.json'))) < 2 and process.poll() is None \
                            and time.monotonic() < deadline:
                        time.sleep(.02)
                    files = sorted(ready.glob('*.json'))
                    self.assertEqual(len(files), 2, 'two workers never became active')
                    identities = [i for f in files for i in json.loads(f.read_text())]
                    if mode in ('wrapper', 'direct'):
                        os.kill(process.pid, signal.SIGTERM)
                    else:  # The parallel coordinator itself: parent of the first worker.
                        coordinator = parent(identities[0][0])
                        os.kill(coordinator, signal.SIGTERM)
                    output, _ = process.communicate(timeout=20)
                    self.assertEqual(process.returncode, 128 + signal.SIGTERM, output)
                    workers = identities[0::2]  # Each file holds [worker, its child].
                    for item in (workers if mode == 'direct' else identities):
                        self.assertFalse(running(item), f'{item} survived cancellation\n{output}')
                    self.assertFalse(later.exists(), 'a unit was scheduled after cancellation')
                finally:
                    for item in identities:
                        if running(item):
                            os.kill(item[0], signal.SIGKILL)
                    if mode == 'direct':
                        # Its own session: fixture children. macOS answers EPERM for a group of zombies.
                        with contextlib.suppress(ProcessLookupError, PermissionError):
                            os.killpg(process.pid, signal.SIGKILL)
                    if process.poll() is None:
                        process.kill()
                        process.wait(timeout=5)

    def test_a_second_signal_during_shutdown_still_kills_workers_and_reports_cancellation(self):
        ready, terminated = self.root / 'ready', self.root / 'terminated'
        ready.mkdir()
        terminated.mkdir()
        for name in ('A', 'B'):
            (self.tests / f'test_{name.lower()}.py').write_text(
                'import os, signal, time, unittest\nfrom pathlib import Path\n'
                f'class {name}(unittest.TestCase):\n def test_sleep(self):\n'
                f'  signal.signal(signal.SIGTERM, lambda *_: Path({str(terminated)!r}, "{name}").touch())\n'
                f'  Path({str(ready)!r}, "{name}").write_text(str(os.getpid()))\n'
                '  while True: time.sleep(60)\n')
        process = subprocess.Popen(
            [sys.executable, '-B', str(ROOT / 'check-unittest.py'), str(self.tests), '--jobs', '2'],
            cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True,
            env={**os.environ, 'TMPDIR': str(self.root)})
        workers = []
        try:
            deadline = time.monotonic() + 20
            while len(list(ready.iterdir())) < 2 and process.poll() is None and time.monotonic() < deadline:
                time.sleep(.02)
            workers = [identity(int(f.read_text())) for f in ready.iterdir()]
            self.assertEqual(len(workers), 2, 'two workers never became active')
            os.kill(process.pid, signal.SIGTERM)
            # Both workers got stop()'s SIGTERM and survive it: the coordinator is in its grace period.
            deadline = time.monotonic() + 20
            while len(list(terminated.iterdir())) < 2 and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertEqual(len(list(terminated.iterdir())), 2, 'the coordinator never began stopping workers')
            self.assertTrue(all(running(item) for item in workers))  # Control: still inside the grace.
            os.kill(process.pid, signal.SIGTERM)
            output, _ = process.communicate(timeout=20)
            self.assertEqual(process.returncode, 128 + signal.SIGTERM, output)
            self.assertNotIn('Traceback', output)
            for item in workers:
                self.assertFalse(running(item), f'{item} survived cancellation\n{output}')
        finally:
            with contextlib.suppress(ProcessLookupError, PermissionError):  # EPERM: macOS, zombies only.
                os.killpg(process.pid, signal.SIGKILL)
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)


class Checks(unittest.TestCase):
    check_parallel_split = True  # Independent, slow methods: schedule each on its own.
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='check tests ')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def cli(self, *args, env=None, cwd=None):
        return subprocess.run([sys.executable, '-B', str(RUN), *args], cwd=cwd or self.root,
                              env=env, text=True, capture_output=True, timeout=15)

    def unittest_cli(self, tests, *args):
        """Every scenario runs serially and with workers; both must classify it identically."""
        command = ('--', sys.executable, '-B', str(ROOT / 'check-unittest.py'), str(tests), *args)
        # Its duration hints go with the fixture.
        env = {**os.environ, 'TMPDIR': str(self.root), 'XDG_CACHE_HOME': str(self.root / 'cache')}
        serial, parallel = self.cli(*command, env=env), self.cli(*command, '--jobs', '3', env=env)
        self.assertEqual(parallel.returncode, serial.returncode, serial.stderr + '\n----\n' + parallel.stderr)
        self.assertEqual('blocked:' in parallel.stderr, 'blocked:' in serial.stderr, parallel.stderr)
        self.assertEqual(sorted(parallel.stdout.splitlines()), sorted(serial.stdout.splitlines()))
        return parallel

    def test_log_tail_cannot_hide_failure_and_success_is_observed(self):
        for code in (0, 7):
            with self.subTest(code=code):
                log = self.root / 'check log.txt'
                result = self.cli('--log', str(log), '--tail', '1', '--', sys.executable, '-c',
                                  f'print("first"); print("last"); raise SystemExit({code})')
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertEqual(result.stdout, 'last\n')
                self.assertIn('passed' if code == 0 else 'failed', result.stderr)
                self.assertEqual(log.read_text(), 'first\nlast\n')

    def test_a_reader_that_stops_early_cannot_change_the_result(self):
        command = [sys.executable, '-B', str(RUN), '--log', str(self.root / 'check log.txt'), '--']
        with self.subTest(reader='closed before a short tail'):
            read, write = os.pipe()
            os.close(read)
            try:
                result = subprocess.run([*command, sys.executable, '-c', 'print("x"); raise SystemExit(7)'],
                                        cwd=self.root, stdout=write, stderr=subprocess.PIPE, text=True, timeout=15)
            finally:
                os.close(write)
            self.assertEqual(result.returncode, 7, result.stderr)
            self.assertIn('failed (exit 7)', result.stderr)
            self.assertEqual((self.root / 'check log.txt').read_text(), 'x\n')
        with self.subTest(reader='one line of a tail larger than the pipe'):
            process = subprocess.Popen([*command, sys.executable, '-c', 'print("first"); print("X" * 262144)'],
                                       cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.assertEqual(process.stdout.readline(), 'first\n')
            process.stdout.close()
            stderr = process.stderr.read()
            process.stderr.close()
            self.assertEqual(process.wait(timeout=15), 0, stderr)
            self.assertIn('passed (exit 0)', stderr)
            self.assertEqual(len((self.root / 'check log.txt').read_text()), len('first\n') + 262145)

    def test_the_bundled_runner_reports_blocked_and_other_125s_fail(self):
        tests = self.root / 'tests'
        tests.mkdir()
        (tests / 'test_ok.py').write_text('import unittest\nclass T(unittest.TestCase):\n def test_ok(self): pass\n')
        result = self.cli('--', sys.executable, '-B', str(ROOT / 'check-unittest.py'), str(tests),
                          '--require', 'agent_check_missing_module_xyz')
        self.assertEqual(result.returncode, check_env.BLOCKED, result.stderr)
        self.assertIn('agent-check: blocked (exit 125)', result.stderr)
        helper = self.root / 'bin/python-lint'
        helper.parent.mkdir()
        helper.write_text(f'#!{shutil.which("sh")}\nexit 125\n')
        helper.chmod(0o755)
        env = {**os.environ, 'PATH': f'{helper.parent}{os.pathsep}{os.environ["PATH"]}'}
        for command in ([sys.executable, '-c', 'raise SystemExit(125)'],
                        ['python-lint', '-B', str(ROOT / 'check-unittest.py')]):
            with self.subTest(command=command[0]):
                result = self.cli('--', *command, env=env)
                self.assertEqual(result.returncode, check_env.BLOCKED, result.stderr)
                self.assertIn('agent-check: failed (exit 125)', result.stderr)

    def test_missing_executable_is_named_blocker(self):
        result = self.cli('--', '/missing/check-command')
        self.assertEqual(result.returncode, check_env.BLOCKED)
        self.assertIn('blocked', result.stderr)
        self.assertIn('/missing/check-command', result.stderr)

    def test_timeout_and_signal_remain_nonzero(self):
        result = self.cli('--timeout', '.05', '--', sys.executable, '-c', 'import time; time.sleep(10)')
        self.assertEqual(result.returncode, 124, result.stderr)
        result = self.cli('--', sys.executable, '-c', 'import os, signal; os.kill(os.getpid(), signal.SIGTERM)')
        self.assertEqual(result.returncode, 128 + signal.SIGTERM, result.stderr)

    def test_non_finite_or_nonpositive_timeouts_are_usage_errors(self):
        marker = self.root / 'ran'
        for value in ('nan', 'inf', '-inf', '0', '-1'):
            with self.subTest(value):
                result = self.cli(f'--timeout={value}', '--', sys.executable, '-c',
                                  f'open({str(marker)!r}, "w").close()')
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn('finite positive timeout', result.stderr)
                self.assertFalse(marker.exists())

    def test_relative_path_is_resolved_in_child_working_directory(self):
        binary = self.root / 'bin/check-fixture'
        binary.parent.mkdir()
        binary.write_text(f'#!{sys.executable}\nraise SystemExit(19)\n')
        binary.chmod(0o755)
        result = self.cli('--', 'check-fixture', env={**os.environ, 'PATH': 'bin'})
        self.assertEqual(result.returncode, 19, result.stderr)

    def test_scratch_invalid_tmpdir_and_review_tree_fall_back(self):
        prefix = self.root / 'prefix'
        (prefix / 'tmp').mkdir(parents=True)
        with check_env.scratch({'TMPDIR': str(self.root / 'missing'), 'PREFIX': str(prefix)}) as directory:
            self.assertEqual(Path(directory).parent, prefix / 'tmp')
        with check_env.scratch({'TMPDIR': str(self.root), 'PREFIX': str(prefix)}, outside=self.root) as directory:
            self.assertFalse(Path(directory).is_relative_to(self.root))
        with mock.patch.object(check_env.tempfile, 'TemporaryDirectory', side_effect=OSError('unwritable')):
            with self.assertRaisesRegex(check_env.Unavailable, 'no writable'):
                check_env.scratch({})

    def test_scratch_beneath_non_git_working_directory_is_usable(self):
        prefix = self.root / 'prefix'
        scratch = prefix / 'tmp'
        scratch.mkdir(parents=True)
        env = {**os.environ, 'PREFIX': str(prefix), 'TMPDIR': str(scratch)}
        before = dict(env)
        _, child = check_env.command([sys.executable, '-c', 'pass'], prefix, env)
        self.assertEqual(child['TMPDIR'], str(scratch))
        result = self.cli('--', sys.executable, '-c',
                          'import os; print(os.environ["TMPDIR"]); raise SystemExit(23)', cwd=prefix, env=env)
        self.assertEqual(result.returncode, 23, result.stderr)
        self.assertEqual(result.stdout.strip(), str(scratch))
        self.assertEqual(env, before)

    def test_native_shell_gets_preload_before_shebang_execution(self):
        prefix = Path(os.environ.get('PREFIX', sys.base_prefix))
        library = prefix / 'lib/libtermux-exec-ld-preload.so'
        if not library.is_file():
            self.skipTest('Termux exec interceptor unavailable')
        script = self.root / 'script with spaces'
        script.write_text('#!/usr/bin/env sh\nprintf "reached\\n"\nexit 23\n')
        script.chmod(0o755)
        env = {**os.environ, 'PREFIX': str(prefix)}
        env.pop('LD_PRELOAD', None)
        env.pop('LD_LIBRARY_PATH', None)
        before = dict(env)
        raw = subprocess.run([str(prefix / 'bin/bash'), '-c', 'exec "$1"', '_', str(script)],
                             env=env, text=True, capture_output=True)
        self.assertNotEqual(raw.returncode, 23, 'negative control unexpectedly reached the script')
        unrelated = prefix / 'lib/libz.so'
        self.assertTrue(unrelated.is_file(), f'native preload control unavailable: {unrelated}')
        for preload in (None, '', str(unrelated), f'{library}:{unrelated}', f'{unrelated} {library}'):
            with self.subTest(preload=preload):
                child_env = dict(env)
                if preload is not None:
                    child_env['LD_PRELOAD'] = preload
                original = dict(child_env)
                repaired = self.cli('--', str(script), env=child_env)
                self.assertEqual(repaired.returncode, 23, repaired.stderr)
                self.assertEqual(repaired.stdout, 'reached\n')
                _, child = check_env.command([sys.executable, '-c', 'pass'], self.root, child_env)
                if preload and str(library) in preload:
                    self.assertEqual(child['LD_PRELOAD'], preload, 'existing interceptor was duplicated')
                elif preload:
                    self.assertIn(preload, child['LD_PRELOAD'])
                self.assertEqual(child_env, original)
        self.assertEqual(env, before)

    def test_unittest_durations_preserve_python_311_default_and_reject_explicit_option(self):
        runner = load('checks_unittest_compatibility', 'check-unittest.py')
        tests = self.root / 'compatibility'
        tests.mkdir()
        (tests / 'test_control.py').write_text(
            'import unittest\nclass T(unittest.TestCase):\n def test_ok(self): pass\n')
        native = unittest.TextTestRunner

        def python311_runner(*args, **kwargs):
            self.assertNotIn('durations', kwargs)
            return native(*args, **kwargs)

        with mock.patch.object(runner.sys, 'version_info', (3, 11)), \
                mock.patch.object(runner.unittest, 'TextTestRunner', side_effect=python311_runner) as constructor, \
                contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(runner.main([str(tests)]), 0)
            self.assertEqual(constructor.call_count, 1)
            self.assertEqual(runner.main([str(tests), '--durations', '0']), check_env.BLOCKED)
            self.assertEqual(constructor.call_count, 1)
            self.assertIn('Python 3.12', errors.getvalue())

        def python312_runner(*args, durations, **kwargs):
            self.assertEqual(durations, 0)
            return native(*args, **kwargs)  # the native runner may predate durations

        with mock.patch.object(runner.sys, 'version_info', (3, 12)), \
                mock.patch.object(runner.unittest, 'TextTestRunner', side_effect=python312_runner) as constructor, \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(runner.main([str(tests), '--durations', '0']), 0)
            self.assertEqual(constructor.call_count, 1)

    def test_discovery_source_errors_fail_and_sibling_tests_still_run(self):
        tests = self.root / 'discovery'
        tests.mkdir()
        broken = tests / 'test_broken.py'
        sibling = tests / 'test_sibling.py'
        for body, error in [('undefined_fixture_name\n', 'NameError'),
                            ('def broken(:\n', 'SyntaxError'),
                            ('from unittest import undefined_fixture_name\n', 'ImportError'),
                            ('import absent_check_fixture_package\n', 'ModuleNotFoundError')]:
            for sibling_fails in (False, True):
                with self.subTest(error=error, sibling_fails=sibling_fails):
                    broken.write_text(body)
                    sibling.write_text('import unittest\nclass T(unittest.TestCase):\n'
                                       ' def test_sibling(self):\n  print("SIBLING_EXECUTED")\n'
                                       + ('  self.fail("sibling assertion")\n' if sibling_fails else ''))
                    result = self.unittest_cli(tests)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn(error, result.stderr)
                    self.assertIn('SIBLING_EXECUTED', result.stdout)
                    self.assertNotIn('blocked:', result.stderr)

    def test_load_tests_preserves_missing_dependency_metadata(self):
        dependency = 'absent_check_fixture_package'
        for package in (False, True):
            tests = self.root / ('package_hooks' if package else 'module_hooks')
            tests.mkdir()
            if package:
                module = tests / 'test_package'
                module.mkdir()
                module = module / '__init__.py'
            else:
                module = tests / 'test_hook.py'
            for label, body, requirements, expected in [
                    ('declared dependency', f'import {dependency}', ['--require', dependency], check_env.BLOCKED),
                    ('undeclared dependency', f'import {dependency}', [], 1),
                    ('source error', 'raise NameError("hook regression")', ['--require', dependency], 1),
                    ('valid hook', 'return tests', [], 0)]:
                with self.subTest(package=package, case=label):
                    module.write_text('import unittest\nclass T(unittest.TestCase):\n'
                                      ' def test_ok(self): pass\n'
                                      'def load_tests(loader, tests, pattern):\n'
                                      f' {body}\n')
                    result = self.unittest_cli(tests, *requirements)
                    self.assertEqual(result.returncode, expected, result.stderr)
                    self.assertEqual('blocked:' in result.stderr, expected == check_env.BLOCKED)

    def test_subtest_errors_preserve_source_failure_precedence(self):
        tests = self.root / 'subtests'
        tests.mkdir()
        dependency = 'absent_check_fixture_package'
        missing = f'  with self.subTest("dependency"): import {dependency}\n'
        source = '  with self.subTest("source"): raise NameError("source regression")\n'
        unknown = '  with self.subTest("unknown"): import absent_check_source_module\n'
        for label, body, expected in [
                ('source first', ' def test_mixed(self):\n' + source + missing, 1),
                ('source last', ' def test_mixed(self):\n' + missing + source, 1),
                ('unknown import first', ' def test_mixed(self):\n' + unknown + missing, 1),
                ('separate parent tests', ' def test_a(self):\n' + source
                 + ' def test_b(self):\n' + missing, 1),
                ('dependencies only', ' def test_mixed(self):\n' + missing * 2, check_env.BLOCKED)]:
            with self.subTest(label=label):
                (tests / 'test_subtests.py').write_text('import unittest\nclass T(unittest.TestCase):\n' + body)
                result = self.unittest_cli(tests, '--require', dependency)
                self.assertEqual(result.returncode, expected, result.stderr)
                self.assertIn('errors=2', result.stderr)
                if expected == 1:
                    self.assertNotIn('blocked:', result.stderr)
                else:
                    self.assertIn('blocked:', result.stderr)

    def test_error_classification_does_not_retain_test_local_fixtures(self):
        runner = load('checks_unittest', 'check-unittest.py')

        class Payload:
            pass

        for resultclass in (unittest.TextTestResult, runner.Result):
            with self.subTest(resultclass=resultclass.__name__):
                references = []

                class Probe(unittest.TestCase):
                    def test_error(self):
                        payload = Payload()
                        references.append(weakref.ref(payload))
                        raise RuntimeError('fixture error')

                    def test_subtest_error(self):
                        with self.subTest('calendar'):
                            payload = Payload()
                            references.append(weakref.ref(payload))
                            raise ModuleNotFoundError('missing fixture dependency', name='fixture_dependency')

                result = unittest.TextTestRunner(stream=io.StringIO(), resultclass=resultclass).run(
                    unittest.TestSuite([Probe('test_error'), Probe('test_subtest_error')]))
                self.assertEqual(len(result.errors), 2)
                self.assertEqual(len(references), 2)
                gc.collect()
                # Keep result alive: only its metadata should survive each test.
                self.assertEqual([reference() is None for reference in references], [True, True])

    def test_missing_declared_dependency_blocks_skips_but_source_failures_win(self):
        tests = self.root / 'discovery'
        tests.mkdir()
        dependency = 'absent_check_fixture_package'
        test = tests / 'test_prerequisite.py'
        for body, expected in [
                ('import unittest\n@unittest.skip("intentional opt-in")\n'
                 'class T(unittest.TestCase):\n def test_optional(self): pass\n', check_env.BLOCKED),
                (f'import {dependency}\n', check_env.BLOCKED),
                ('import unittest\nclass T(unittest.TestCase):\n'
                 f' def test_import(self): import {dependency}\n', check_env.BLOCKED),
                ('import unittest\nclass T(unittest.TestCase):\n'
                 f' def test_import(self):\n  with self.subTest("calendar"): import {dependency}\n', check_env.BLOCKED),
                ('raise SyntaxError("source regression")\n', 1),
                ('import unittest\nclass T(unittest.TestCase):\n'
                 ' def test_bad(self): self.fail("source regression")\n', 1)]:
            with self.subTest(body=body):
                test.write_text(body)
                result = self.unittest_cli(tests, '--require', dependency)
                self.assertEqual(result.returncode, expected, result.stderr)
                if expected == check_env.BLOCKED:
                    self.assertIn('blocked:', result.stderr)
                    self.assertIn(dependency, result.stderr)
                else:
                    self.assertNotIn('blocked:', result.stderr)
        # Intentional opt-in skips remain successful without missing prerequisites.
        test.write_text('import unittest\n@unittest.skip("intentional opt-in")\n'
                        'class T(unittest.TestCase):\n def test_optional(self): pass\n')
        result = self.unittest_cli(tests)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_renamed_local_import_is_failed_not_blocked(self):
        tests, library = self.root / 'discovery', self.root / 'lib'
        tests.mkdir()
        library.mkdir()
        helper = library / 'helper.py'
        helper.write_text('VALUE = 42\n')
        (tests / 'test_local.py').write_text(
            f'import sys, unittest\nsys.path.insert(0, {str(library)!r})\nimport helper\n'
            'class T(unittest.TestCase):\n def test_value(self): self.assertEqual(helper.VALUE, 42)\n')
        self.assertEqual(self.unittest_cli(tests).returncode, 0)
        helper.rename(library / 'helper_renamed.py')
        result = self.unittest_cli(tests)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("No module named 'helper'", result.stderr)
        self.assertNotIn('blocked:', result.stderr)

    def test_guidance_leaves_codex_instructions_untouched_and_is_idempotent(self):
        codex = self.root / '.codex/AGENTS.md'
        codex.parent.mkdir()
        codex.write_text('Existing user instructions.\n')
        installer.install_guidance(self.root)
        rule = self.root / harness_config.CHECK_GUIDANCE
        first = rule.read_text()
        installer.install_guidance(self.root)
        self.assertEqual(rule.read_text(), first)
        self.assertEqual(codex.read_text(), 'Existing user instructions.\n')
        self.assertEqual(first.count(installer.BEGIN), 1)
        self.assertIn(str(ROOT / 'run-check.py'), first)
        self.assertNotIn('__CHECK_COMMAND__', first)
        rule.write_text('User-owned rule\n')
        with self.assertRaisesRegex(RuntimeError, 'unrelated check guidance'):
            installer.install_guidance(self.root)
        self.assertEqual(rule.read_text(), 'User-owned rule\n')

    def test_guidance_preserves_other_content_and_rejects_malformed_markers(self):
        rule = self.root / harness_config.CHECK_GUIDANCE
        rule.parent.mkdir(parents=True)
        installer.install_guidance(self.root)
        rule.write_text('Existing instructions.\n' + rule.read_text() + '\nTrailing instructions.\n')
        installer.install_guidance(self.root)
        self.assertTrue(rule.read_text().startswith('Existing instructions.\n'))
        self.assertTrue(rule.read_text().endswith('\nTrailing instructions.\n'))
        rule.write_text(installer.BEGIN + '\nmalformed markers\n')
        with self.assertRaisesRegex(RuntimeError, 'invalid managed'):
            installer.install_guidance(self.root)
        self.assertFalse((self.root / '.codex/AGENTS.md').exists())


    def test_check_scratch_avoids_checkout_from_root_and_subdirectory(self):
        repo = self.root / 'checkout'
        repo.mkdir()
        for arguments in [('init', '-q'), ('-c', 'user.name=Check Fixture',
                          '-c', 'user.email=checks@example.invalid', '-c', 'core.hooksPath=/dev/null',
                          'commit', '--allow-empty', '-qm', 'Fixture')]:
            subprocess.run(['git', '-C', str(repo), *arguments], check=True, capture_output=True)
        # A suite that fails when Git can discover a repository above its scratch.
        (repo / 'test_scratch_fixture.py').write_text(
            'import subprocess, tempfile, unittest\n'
            'class T(unittest.TestCase):\n'
            ' def test_scratch_is_outside_any_checkout(self):\n'
            '  found = subprocess.run(["git", "-C", tempfile.gettempdir(), "rev-parse", "--git-dir"],\n'
            '                         capture_output=True)\n'
            '  self.assertNotEqual(found.returncode, 0, found.stdout)\n')
        inside = repo / 'tmp'
        inside.mkdir()
        nested = repo / 'nested'
        nested.mkdir()
        inner = repo / 'inner'
        subprocess.run(['git', 'init', '-q', str(inner)], check=True, capture_output=True)
        copy = self.root / 'disposable-copy'
        copy.mkdir()
        env = {**os.environ, 'TMPDIR': str(inside), 'PYTHONPATH': str(repo)}
        before = dict(env)
        command = [sys.executable, '-B', '-m', 'unittest', 'test_scratch_fixture']
        raw = subprocess.run(command, cwd=repo, env=env, text=True, capture_output=True, timeout=15)
        self.assertEqual(raw.returncode, 1, raw.stderr)  # the unrepaired control fails
        self.assertIn('FAILED (failures=1)', raw.stderr)
        for marker in ('directory', 'file'):
            if marker == 'file':
                (repo / '.git').rename(repo / 'git-data')
                (repo / '.git').write_text('gitdir: git-data\n')
            for cwd in (repo, nested, inner, copy):
                with self.subTest(marker=marker, cwd=cwd):
                    repaired = self.cli('--', *command, cwd=cwd, env=env)
                    self.assertEqual(repaired.returncode, 0, repaired.stderr)
                    self.assertIn('Ran 1 test', repaired.stderr)
        self.assertEqual(env, before)


class Installer(unittest.TestCase):
    """Fresh install, upgrade over agent-config's wrapper, foreign commands and rollback."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='ac install ')
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.bin = self.home / '.local/bin'
        self.data = self.home / '.local/share'
        self.legacy = self.data / 'agent-config/bin/agent-check'
        # Destinations the tests install into are on PATH, so upgrades retire the old command;
        # tests of the off-PATH behaviour start from original_path.
        self.original_path = os.environ.get('PATH', os.defpath)
        reachable = [self.bin, self.home / 'bin', self.home / 'somewhere', self.home / 'scratch bin',
                     self.legacy.parent]
        patcher = mock.patch.dict(os.environ, {
            'XDG_DATA_HOME': str(self.data),
            'PATH': os.pathsep.join([*map(str, reachable), self.original_path])})
        patcher.start()
        self.addCleanup(patcher.stop)

    def install(self, root=None):
        if root is None:
            return installer.install(self.home)
        with mock.patch.object(installer, 'ROOT', root):
            return installer.install(self.home)

    def old_wrapper(self, checkout_name='agent-config'):
        """The exact wrapper agent-config's generator wrote, for a checkout of that name."""
        script = self.home / 'src' / checkout_name / 'toolkit/run-check.sh'
        self.legacy.parent.mkdir(parents=True, exist_ok=True)
        installer.generate(script, self.legacy)
        return self.legacy.read_bytes()

    def run_command(self, target, code=9, cwd=None):
        return subprocess.run([str(target), '--', sys.executable, '-c', f'raise SystemExit({code})'],
                              cwd=cwd or self.home, text=True, capture_output=True, timeout=15)

    def fake_bash_dir(self, name, sibling_exit):
        """A directory whose bash is the real one, beside a python3 that exits sibling_exit:
        the wrapper generated from it names this bash, so this python3 is its sibling. Outside
        the fixture home, whose name has a space, because a shebang path cannot."""
        temporary = tempfile.TemporaryDirectory(prefix='acbash-')
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name) / name.replace(' ', '-')
        directory.mkdir()
        bash = shutil.which('bash')
        (directory / 'bash').symlink_to(bash)
        for tool in ('dirname', 'chmod'):  # What the wrapper and its generator run besides builtins.
            (directory / tool).symlink_to(shutil.which(tool))
        python = directory / 'python3'
        python.write_text(f'#!{bash}\nexit {sibling_exit}\n')
        python.chmod(0o755)
        return directory

    def test_an_install_that_cannot_start_a_check_is_undone(self):
        """No supported Python beside Bash or on PATH: nothing new stays, an old command keeps working."""
        fake = self.fake_bash_dir('fake bash', 125)
        with mock.patch.dict(os.environ, {'PATH': os.pathsep.join([str(fake), str(self.bin)])}):
            with self.assertRaisesRegex(RuntimeError, 'could not run a check'):
                self.install()
            self.assertFalse((self.bin / 'agent-check').exists())
            old = self.old_wrapper()
            self.legacy.chmod(0o750)
            with self.assertRaisesRegex(RuntimeError, 'could not run a check'):
                self.install()
        self.assertFalse((self.bin / 'agent-check').exists())
        self.assertEqual(self.legacy.read_bytes(), old)
        self.assertEqual(stat.S_IMODE(self.legacy.stat().st_mode), 0o750)
        self.assertFalse(installer.record_file(self.home).exists())

    def test_an_old_python_beside_bash_falls_back_to_a_supported_one_on_path(self):
        fake = self.fake_bash_dir('old bash', 1)  # Exit 1: the version probe's answer for < 3.11.
        newer = self.home / 'newer python'
        newer.mkdir()
        (newer / 'python3.11').symlink_to(sys.executable)
        path = os.pathsep.join([str(fake), str(newer), str(self.bin), self.original_path])
        with mock.patch.dict(os.environ, {'PATH': path}):
            target = self.install()
            self.assertEqual(self.run_command(target, code=7).returncode, 7)

    def test_the_check_sees_a_project_venv_first_on_path(self):
        venv = self.home / 'project venv'
        subprocess.run([sys.executable, '-m', 'venv', '--without-pip', str(venv)], check=True,
                       capture_output=True, timeout=120)
        target = self.install()
        env = {**os.environ, 'PATH': f'{venv / "bin"}{os.pathsep}{os.environ["PATH"]}'}
        result = subprocess.run([str(target), '--', 'python3', '-c', 'import sys; print(sys.prefix)'],
                                cwd=self.home, env=env, text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(Path(result.stdout.strip()).resolve(), venv.resolve())

    def test_an_upgrade_off_path_keeps_the_old_command_until_rerun_on_path(self):
        old = self.old_wrapper()
        with mock.patch.dict(os.environ, {'PATH': self.original_path}), \
                contextlib.redirect_stderr(io.StringIO()) as stderr:
            target = self.install()
        self.assertIn(f'kept {self.legacy}', stderr.getvalue())
        self.assertEqual(self.legacy.read_bytes(), old)
        self.assertEqual(self.run_command(target, code=7).returncode, 7)
        self.assertFalse(installer.record_file(self.home).exists())
        # Rerun with the destination on PATH: the upgrade finishes and stays reversible.
        self.assertEqual(self.install(), target)
        self.assertFalse(self.legacy.exists())
        self.assertEqual(installer.load_records(self.home)[-1]['prior'], 'ours')
        installer.rollback(self.home)
        self.assertEqual(self.legacy.read_bytes(), old)
        self.assertEqual(self.run_command(target, code=7).returncode, 7)

    def test_fresh_install_is_idempotent_and_runs_from_an_unrelated_directory(self):
        target = self.install()
        self.assertEqual(target, self.bin / 'agent-check')
        first = target.read_bytes()
        self.assertEqual(self.install().read_bytes(), first)
        elsewhere = self.home / 'unrelated'
        elsewhere.mkdir()
        self.assertEqual(self.run_command(target, cwd=elsewhere).returncode, 9)
        self.assertFalse(self.legacy.exists())

    def test_the_command_runs_under_native_python_while_the_check_keeps_path(self):
        target = self.install()
        shim = self.home / 'old venv/bin/python3'
        shim.parent.mkdir(parents=True)
        shim.write_text(f'#!{shutil.which("sh")}\nexit 99\n')
        shim.chmod(0o755)
        env = {**os.environ, 'PATH': f'{shim.parent}{os.pathsep}{os.environ["PATH"]}'}
        result = subprocess.run([str(target), '--', 'python3', '-c', 'pass'], cwd=self.home, env=env,
                                text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 99, result.stderr)
        self.assertIn('agent-check: failed (exit 99)', result.stderr)  # Only the started wrapper prints it.

    def test_failing_child_keeps_its_status_through_log(self):
        target = self.install()
        log = self.home / 'check log.txt'
        result = subprocess.run([str(target), '--log', str(log), '--tail', '1', '--', sys.executable, '-c',
                                 'print("one"); print("two"); raise SystemExit(7)'],
                                cwd=self.home, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual(result.stdout, 'two\n')
        self.assertEqual(log.read_text(), 'one\ntwo\n')

    def test_upgrade_moves_the_old_generated_wrapper_aside_and_rollback_restores_it(self):
        # A newline or control character makes Bash's %q write the $'...' form.
        for name in ('agent-config', 'checkout with spaces', "quote'and$dollar", 'line\nbreak', 'ctl\x01char'):
            with self.subTest(checkout=name):
                old = self.old_wrapper(name)
                target = self.install()
                self.assertFalse(self.legacy.exists())
                self.assertEqual(self.run_command(target).returncode, 9)
                backups = list((self.home / '.local/state/agent-check/backups').glob('agent-check.*'))
                self.assertTrue(any(path.read_bytes() == old for path in backups))
                self.assertEqual(installer.rollback(self.home), self.legacy)
                self.assertEqual(self.legacy.read_bytes(), old)
                self.assertFalse(target.exists())
                with self.assertRaisesRegex(RuntimeError, 'nothing to roll back'):
                    installer.rollback(self.home)
                self.legacy.unlink()
        with self.subTest(record='written by the first agent-check installer'):
            old = self.old_wrapper()
            target = self.install()
            record = installer.load_records(self.home)[0]
            first = {key: record[key] for key in ('original', 'backup', 'installed')}
            installer.record_file(self.home).write_text(json.dumps({**first, 'installed': 'bin/agent-check'}))
            with self.assertRaisesRegex(RuntimeError, 'relative path'):
                installer.rollback(self.home)
            self.assertTrue(installer.record_file(self.home).exists())
            installer.record_file(self.home).write_text(json.dumps(first))
            self.assertEqual(installer.rollback(self.home), self.legacy)
            self.assertEqual(self.legacy.read_bytes(), old)
            self.assertFalse(target.exists())

    def test_a_toolkit_wrapper_away_from_agent_configs_install_path_is_not_replaced(self):
        target = self.bin / 'agent-check'
        self.bin.mkdir(parents=True)
        installer.generate(self.home / 'personal/toolkit/run-check.sh', target)
        mine = target.read_bytes()
        with self.assertRaisesRegex(RuntimeError, 'unrelated command'):
            self.install()
        self.assertEqual(target.read_bytes(), mine)

    def test_rollback_after_a_relative_bin_dir_acts_on_the_installed_path_only(self):
        old = self.old_wrapper()
        env = {**os.environ, 'HOME': str(self.home), 'XDG_DATA_HOME': str(self.data)}
        script = [sys.executable, '-B', str(ROOT / 'install-checks.py')]
        result = subprocess.run([*script, '--bin-dir', 'bin'], cwd=self.home, env=env, text=True,
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        installed = self.home / 'bin/agent-check'
        decoy = self.home / 'elsewhere/bin/agent-check'
        decoy.parent.mkdir(parents=True)
        shutil.copy2(installed, decoy)
        result = subprocess.run([*script, '--rollback'], cwd=decoy.parent.parent, env=env, text=True,
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(installed.exists())
        self.assertTrue(decoy.exists())
        self.assertEqual(self.legacy.read_bytes(), old)

    def test_in_place_upgrade_of_the_old_wrapper_is_backed_up_and_reversible(self):
        old = self.old_wrapper()
        self.legacy.chmod(0o700)
        target = installer.install(self.home, bin_dir=self.legacy.parent)
        self.assertEqual(target, self.legacy)
        self.assertNotEqual(target.read_bytes(), old)
        self.assertEqual(installer.rollback(self.home), self.legacy)
        self.assertEqual(self.legacy.read_bytes(), old)
        self.assertEqual(self.legacy.stat().st_mode & 0o7777, 0o700)
        self.assertFalse(installer.record_file(self.home).exists())

    def test_rollback_keeps_a_command_installed_before_the_upgrade(self):
        target = self.install()
        target.chmod(0o700)
        before = target.read_bytes()
        old = self.old_wrapper()
        self.install()
        self.assertFalse(self.legacy.exists())
        self.assertEqual(target.stat().st_mode & 0o7777, 0o700)
        installer.rollback(self.home)
        self.assertEqual(self.legacy.read_bytes(), old)
        self.assertEqual(target.read_bytes(), before)
        self.assertEqual(target.stat().st_mode & 0o7777, 0o700)

    def test_a_failed_upgrade_leaves_a_working_command_and_no_record(self):
        real = os.replace
        for shape in ('distinct', 'in place'):
            with self.subTest(shape=shape):
                old = self.old_wrapper()
                target = installer.command_path(self.legacy.parent if shape == 'in place' else self.bin)
                failed = []

                def replace(source, destination, *args, **kwargs):
                    if Path(destination) == target and not failed:
                        failed.append(destination)
                        if shape == 'in place':  # Published, then a later step fails.
                            real(source, destination)
                        raise OSError(errno.ENOSPC, 'No space left on device')
                    return real(source, destination, *args, **kwargs)

                with mock.patch.object(installer.os, 'link', None, create=True), \
                        mock.patch.object(installer, 'rename_no_replace', side_effect=replace, create=True), \
                        mock.patch.object(installer.os, 'replace', side_effect=replace), \
                        self.assertRaises(OSError):
                    installer.install(self.home, bin_dir=target.parent)
                self.assertEqual(len(failed), 1)
                self.assertEqual(self.legacy.read_bytes(), old)
                if shape == 'distinct':
                    self.assertFalse(target.exists())
                self.assertFalse(installer.record_file(self.home).exists())
                self.legacy.unlink()

    def test_publication_preserves_a_command_created_after_validation(self):
        foreign = b'user command\n'
        chmod = Path.chmod
        target = self.bin / 'agent-check'

        def create_foreign(path, mode):
            result = chmod(path, mode)
            if path.name == 'agent-check' and path.parent.parent == self.bin:
                target.write_bytes(foreign)
                chmod(target, 0o700)
            return result

        for migration in (False, True):
            with self.subTest(migration=migration):
                old = self.old_wrapper() if migration else None
                with mock.patch.object(Path, 'chmod', create_foreign), self.assertRaises(FileExistsError):
                    self.install()
                self.assertEqual(target.read_bytes(), foreign)
                self.assertEqual(target.stat().st_mode & 0o777, 0o700)
                self.assertEqual(self.legacy.exists(), migration)
                if migration:
                    self.assertEqual(self.legacy.read_bytes(), old)
                self.assertFalse(installer.record_file(self.home).exists())
                target.unlink()

    def test_exclusive_publication_fallback_preserves_the_old_command_on_error(self):
        old = self.old_wrapper()
        legacy_script = self.home / 'src/agent-config/toolkit/run-check.sh'
        legacy_script.parent.mkdir(parents=True)
        legacy_script.write_text('exit 43\n')
        target = self.bin / 'agent-check'
        real_open = os.fdopen
        real_chmod = Path.chmod
        reserved = []

        @contextlib.contextmanager
        def fail_write(fd, *args, **kwargs):
            with real_open(fd, *args, **kwargs) as stream:
                if target.exists() and os.path.samestat(os.fstat(fd), target.stat()):
                    self.assertFalse(os.access(target, os.X_OK))
                    reserved.append(fd)

                    def partial_write(data):
                        stream.write(data[:8])
                        raise OSError(errno.ENOSPC, 'simulated failed wrapper write')

                    yield mock.Mock(wraps=stream, write=mock.Mock(side_effect=partial_write))
                else:
                    yield stream

        def occupy(path, mode):
            real_chmod(path, mode)
            if path.name == 'agent-check' and path.parent.parent == self.bin:
                target.write_bytes(b'foreign')

        unsupported = OSError(errno.ENOSYS, 'atomic publication unavailable')
        with mock.patch.object(installer.os, 'link', None, create=True), \
                mock.patch.object(installer, 'rename_no_replace', side_effect=unsupported, create=True):
            with mock.patch.object(installer.os, 'fdopen', fail_write), self.assertRaises(OSError) as failure:
                self.install()
            self.assertEqual(failure.exception.errno, errno.ENOSPC)
            self.assertTrue(reserved)
            self.assertFalse(target.exists())
            self.assertEqual(self.legacy.read_bytes(), old)
            self.assertEqual(self.run_command(self.legacy).returncode, 43)
            self.assertFalse(installer.record_file(self.home).exists())

            with mock.patch.object(Path, 'chmod', occupy), self.assertRaises(FileExistsError):
                self.install()
            self.assertEqual(target.read_bytes(), b'foreign')
            self.assertEqual(self.legacy.read_bytes(), old)
            target.unlink()
            self.assertEqual(self.install(), target)
            self.assertEqual(self.run_command(target).returncode, 9)

    @unittest.skipUnless(Path('/proc/self/fdinfo').is_dir(), 'needs /proc/self/fdinfo')
    def test_no_descriptor_writes_the_command_while_it_runs(self):
        """Linux refuses to execute a file open for writing (ETXTBSY); every publication path
        must have closed its writer before the installer runs the new command."""
        target = self.bin / 'agent-check'
        real_smoke, writers = installer.smoke, []

        def smoke(path):
            for entry in Path('/proc/self/fd').iterdir():
                try:
                    same = os.path.samestat(os.stat(entry), path.stat())
                    flags = int((Path('/proc/self/fdinfo') / entry.name).read_text().split('flags:')[1].split()[0], 8)
                except (OSError, IndexError, ValueError):
                    continue
                if same and flags & os.O_ACCMODE != os.O_RDONLY:
                    writers.append(entry.name)
            return real_smoke(path)

        unsupported = OSError(errno.ENOSYS, 'atomic publication unavailable')
        for fallback in (False, True):
            with self.subTest(exclusive_fallback=fallback), mock.patch.object(installer, 'smoke', smoke):
                with contextlib.ExitStack() as stack:
                    if fallback:
                        stack.enter_context(mock.patch.object(installer.os, 'link', None, create=True))
                        stack.enter_context(mock.patch.object(installer, 'rename_no_replace',
                                                              side_effect=unsupported, create=True))
                    self.assertEqual(self.install(), target)
                self.assertEqual(writers, [])
                target.unlink()

    def test_installer_lock_serializes_history_across_paths(self):
        old = self.old_wrapper()
        directory = installer.state_dir(self.home)
        directory.mkdir(parents=True)
        lock = directory / 'installer.lock'
        cmd = [sys.executable, '-B', '-I', str(ROOT / 'install-checks.py')]
        env = {**os.environ, 'HOME': str(self.home)}

        def cli(*args, data=self.data):
            return subprocess.run([*cmd, *args], cwd=self.home,
                                  env={**env, 'XDG_DATA_HOME': str(data)},
                                  capture_output=True, text=True, timeout=20)

        with lock.open('wb') as holder:
            fcntl.flock(holder, fcntl.LOCK_EX)
            for args in (('--bin-dir', 'somewhere'), ('--rollback',), ('--guidance',)):
                result = cli(*args)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn('retry when it finishes', result.stderr)
            self.assertEqual(self.legacy.read_bytes(), old)
            self.assertFalse(installer.record_file(self.home).exists())
            self.assertFalse((self.home / 'somewhere/agent-check').exists())

        first = cli()
        self.assertEqual(first.returncode, 0, first.stderr)
        alternate = self.home / 'alternate share'
        other = installer.legacy_target(self.home, alternate)
        other.parent.mkdir(parents=True)
        installer.generate(self.home / 'another/toolkit/run-check.sh', other)
        second = cli('--bin-dir', 'somewhere', data=alternate)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(len(installer.load_records(self.home)), 2)
        self.assertEqual(cli('--rollback').returncode, 0)
        self.assertEqual(cli('--rollback').returncode, 0)
        self.assertEqual(self.legacy.read_bytes(), old)
        self.assertTrue(other.is_file())

    def test_rollback_and_guidance_cannot_be_combined(self):
        old = self.old_wrapper()
        result = subprocess.run([sys.executable, '-B', '-I', str(ROOT / 'install-checks.py'), '--rollback', '--guidance'],
                                cwd=self.home, env={**os.environ, 'HOME': str(self.home), 'XDG_DATA_HOME': str(self.data)},
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('not allowed with argument', result.stderr)
        self.assertEqual(self.legacy.read_bytes(), old)
        self.assertFalse((self.home / harness_config.CHECK_GUIDANCE).exists())
        self.assertFalse(installer.state_dir(self.home).exists())

    def test_interrupt_at_retirement_preserves_the_correct_state(self):
        original_unlink = Path.unlink
        original_handler = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, original_handler)
        target = self.bin / 'agent-check'
        for retired in (False, True):
            with self.subTest(retired=retired):
                old = self.old_wrapper()

                def interrupted(path, *args, **kwargs):
                    if path == self.legacy:
                        if retired:
                            original_unlink(path, *args, **kwargs)
                        signal.raise_signal(signal.SIGINT)
                    return original_unlink(path, *args, **kwargs)

                with mock.patch.object(Path, 'unlink', interrupted), self.assertRaises(KeyboardInterrupt):
                    self.install()
                if retired:
                    self.assertFalse(self.legacy.exists())
                    self.assertTrue(target.is_file())
                    self.assertEqual(len(installer.load_records(self.home)), 1)
                    self.assertEqual(self.run_command(target).returncode, 9)
                    installer.rollback(self.home)
                self.assertEqual(self.legacy.read_bytes(), old)
                self.assertFalse(target.exists())
                self.assertFalse(installer.record_file(self.home).exists())

    def test_rollback_restores_a_vacant_in_place_slot(self):
        old = self.old_wrapper()
        self.legacy.chmod(0o700)
        installed = installer.install(self.home, bin_dir=self.legacy.parent)
        moved = self.home / 'moved-aside'
        installed.rename(moved)
        self.assertTrue(moved.is_file())
        self.assertEqual(installer.rollback(self.home), installed)
        self.assertEqual(installed.read_bytes(), old)
        self.assertEqual(installed.stat().st_mode & 0o777, 0o700)

    def test_rollback_refuses_links_in_place_of_backups(self):
        old = self.old_wrapper()
        target = self.install()
        first = target.read_bytes()
        record = installer.load_records(self.home)
        backup = Path(record[-1]['backup'])
        linked = self.home / 'linked'
        backup.unlink()
        backup.symlink_to(linked)
        for data in (old, b'foreign'):
            with self.subTest(data=data):
                linked.write_bytes(data)
                with self.assertRaisesRegex(RuntimeError, 'symlink'):
                    installer.rollback(self.home)
                self.assertEqual(target.read_bytes(), first)
                self.assertFalse(self.legacy.exists())
                self.assertEqual(installer.load_records(self.home), record)

    def test_default_install_after_in_place_has_two_reversible_upgrades(self):
        old = self.old_wrapper()
        in_place = installer.install(self.home, bin_dir=self.legacy.parent)
        own = in_place.read_bytes()
        target = self.install()
        self.assertEqual(target, self.bin / 'agent-check')
        self.assertEqual(self.run_command(target).returncode, 9)
        self.assertFalse(in_place.exists())
        self.assertEqual(len(installer.load_records(self.home)), 2)
        installer.rollback(self.home)
        self.assertFalse(target.exists())
        self.assertEqual(in_place.read_bytes(), own)
        installer.rollback(self.home)
        self.assertEqual(in_place.read_bytes(), old)

    def test_install_repairs_matching_wrapper_and_rollback_restores_its_mode(self):
        target = self.install()
        wanted = target.read_bytes()
        target.chmod(0o644)
        self.assertEqual(self.install(), target)
        self.assertTrue(os.access(target, os.X_OK))
        self.assertEqual(self.run_command(target).returncode, 9)
        target.chmod(0o644)
        old = self.old_wrapper()
        self.install()
        self.assertFalse(self.legacy.exists())
        self.assertEqual(self.run_command(target).returncode, 9)
        installer.rollback(self.home)
        self.assertEqual(self.legacy.read_bytes(), old)
        self.assertEqual(target.read_bytes(), wanted)
        self.assertEqual(target.stat().st_mode & 0o777, 0o644)

    def test_default_install_refreshes_only_an_owned_managed_rule(self):
        self.old_wrapper('old checkout')
        rule = self.home / harness_config.CHECK_GUIDANCE
        rule.parent.mkdir(parents=True)
        interpreter = self.home / 'stable python'
        interpreter.symlink_to(sys.executable)
        previous_runner = self.home / 'src/old checkout/toolkit/run-check.py'

        def previous_rule(runner):
            command = shlex.join([str(interpreter), '-B', str(runner)])
            return (f'before\r\n{installer.BEGIN}\n'
                    f'`{command} -- COMMAND ARGUMENTS`\n{installer.END}\r\nafter\r\n').encode()

        old = previous_rule(previous_runner)
        rule.write_bytes(old)
        rule.chmod(0o640)
        self.install()
        new = rule.read_bytes()
        self.assertIn(shlex.join([str(interpreter), '-B', str(ROOT / 'run-check.py')]).encode(), new)
        saved = list((installer.state_dir(self.home) / 'check-guidance-backups').iterdir())
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0].read_bytes(), old)
        self.assertEqual(saved[0].stat().st_mode & 0o777, 0o640)
        self.assertEqual(rule.stat().st_mode & 0o777, 0o640)
        self.assertTrue(new.startswith(b'before\r\n'))
        self.assertTrue(new.endswith(b'\r\nafter\r\n'))

        # A rerun can identify the legacy runner even after retirement, with and without source metadata.
        records = installer.load_records(self.home)
        for include_source in (True, False):
            with self.subTest(include_source=include_source):
                if not include_source:
                    self.assertTrue(records[-1].pop('source'))
                    installer.save_records(self.home, records)
                rule.write_bytes(old)
                self.install()
                self.assertEqual(rule.read_bytes(), new)

        foreign = previous_rule(self.home / 'unrelated/run-check.py')
        rule.write_bytes(foreign)
        self.install()
        self.assertEqual(rule.read_bytes(), foreign)
        rule.write_bytes(old)
        installer.install(self.home, bin_dir=self.home / 'scratch bin')
        self.assertEqual(rule.read_bytes(), old)
        installer.rollback(self.home)
        self.assertEqual(rule.read_bytes(), old)

    def test_installer_warns_only_when_the_destination_is_off_path(self):
        alias = self.home / 'alias'
        self.bin.mkdir(parents=True)
        alias.symlink_to(self.bin, target_is_directory=True)
        cmd = [sys.executable, '-B', str(ROOT / 'install-checks.py')]
        base_path = self.original_path
        for cwd, entry, expected in ((self.home, '.', True), (self.home, 'alias', False),
                                     (self.bin, '', False)):
            with self.subTest(cwd=cwd, entry=entry):
                env = {**os.environ, 'HOME': str(self.home), 'PATH': f'{entry}{os.pathsep}{base_path}'}
                result = subprocess.run(cmd, env=env, cwd=cwd, capture_output=True, text=True, timeout=20)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual('is not on PATH' in result.stderr, expected, result.stderr)

    def test_rollback_refuses_a_symlink_at_the_installed_path(self):
        for kind in ('dangling', 'to identical bytes'):
            with self.subTest(link=kind):
                self.old_wrapper()
                target = self.install()
                copy = self.home / 'copy'
                copy.write_bytes(target.read_bytes())
                target.unlink()
                target.symlink_to(self.home / 'nowhere' if kind == 'dangling' else copy)
                with self.assertRaisesRegex(RuntimeError, 'symlink'):
                    installer.rollback(self.home)
                self.assertTrue(target.is_symlink())
                self.assertTrue(installer.record_file(self.home).exists())
                target.unlink()
                installer.record_file(self.home).unlink()

    def test_every_retirement_can_be_rolled_back_newest_first(self):
        first = self.old_wrapper('agent-config')
        self.install()
        second = self.old_wrapper('second-config')
        self.install()
        records = installer.load_records(self.home)
        self.assertEqual(len(records), 2)
        backups = [Path(record['backup']) for record in records]
        self.assertNotEqual(backups[0], backups[1])
        self.assertEqual([path.read_bytes() for path in backups], [first, second])
        with self.assertRaisesRegex(RuntimeError, 'does not match'):
            installer.rollback(self.home, bin_dir=self.home / 'elsewhere')
        self.assertEqual(installer.load_records(self.home), records)
        installer.rollback(self.home, bin_dir=self.bin)
        self.assertEqual(self.legacy.read_bytes(), second)
        with self.assertRaisesRegex(RuntimeError, 'changed since the upgrade'):
            installer.rollback(self.home)
        self.assertEqual(installer.load_records(self.home), records[:1])
        self.legacy.rename(self.home / 'second wrapper')
        installer.rollback(self.home)
        self.assertEqual(self.legacy.read_bytes(), first)
        self.assertFalse((self.bin / 'agent-check').exists())

    def test_cli_reports_a_corrupt_record_without_a_traceback(self):
        self.old_wrapper()
        target = self.install()
        record = installer.record_file(self.home)
        record.write_text('{not json')
        result = subprocess.run([sys.executable, '-B', str(ROOT / 'install-checks.py'), '--rollback'],
                                cwd=self.home, text=True, capture_output=True, timeout=30,
                                env={**os.environ, 'HOME': str(self.home), 'XDG_DATA_HOME': str(self.data)})
        self.assertEqual(result.returncode, 1)
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        self.assertTrue(result.stderr.startswith('install-checks: '), result.stderr)
        self.assertEqual(record.read_text(), '{not json')
        self.assertTrue(target.exists())
        self.assertFalse(self.legacy.exists())

    def test_foreign_commands_are_preserved_at_both_paths(self):
        self.legacy.parent.mkdir(parents=True)
        for text in ('user command\n',
                     '# ' + self.old_wrapper().decode().replace('\n', '\n# ') + '\nprintf "user"\n'):
            with self.subTest(text=text):
                self.legacy.write_text(text)
                with self.assertRaisesRegex(RuntimeError, 'unrelated command'):
                    self.install()
                self.assertEqual(self.legacy.read_text(), text)
                self.assertFalse((self.bin / 'agent-check').exists())
        self.legacy.unlink()
        # A wrapper for some other script, generated by the same generator, is not ours either.
        installer.generate(self.home / 'elsewhere/run-other.sh', self.legacy)
        with self.assertRaisesRegex(RuntimeError, 'unrelated command'):
            self.install()
        self.legacy.unlink()
        target = self.install()
        target.write_text('user command')
        with self.assertRaisesRegex(RuntimeError, 'unrelated command'):
            self.install()
        self.assertEqual(target.read_text(), 'user command')
        with self.assertRaisesRegex(RuntimeError, 'nothing to roll back'):
            installer.rollback(self.home)

    def test_rollback_refuses_to_remove_a_changed_command(self):
        self.old_wrapper()
        target = self.install()
        target.write_text('user edit')
        with self.assertRaisesRegex(RuntimeError, 'unrelated command'):
            installer.rollback(self.home)
        self.assertEqual(target.read_text(), 'user edit')
        self.assertFalse(self.legacy.exists())

    def test_install_from_escaped_checkout_paths_uses_actual_generator(self):
        for name in ('checkout with spaces', "quote'and$dollar", 'line\nbreak'):
            with self.subTest(checkout=name):
                checkout = self.home / name
                copy_runtime(checkout)
                target = self.install(checkout)
                first = target.read_bytes()
                self.assertEqual(self.install(checkout).read_bytes(), first)
                self.assertEqual(self.run_command(target).returncode, 9)
                target.unlink()


if __name__ == '__main__':
    unittest.main()
