"""Run one existing unittest suite, refusing empty or unavailable discovery.

With --jobs N > 1, the parent discovers once, then runs scheduling units (one per
test class, one per module for modules that define setUpModule/tearDownModule, or
per method for classes that set `check_parallel_split = True`) in
at most N child processes, longest first. Each child rediscovers the same tree and
runs only its unit's tests, matched by unit and ID, so load_tests, module and class
fixtures behave as in a serial run, and tests in different units may share an ID. The
parent reconciles every discovered ID against what each unit's child reports; a missing
result, crashed worker or unexplained gap is a failure. Test IDs must therefore be the
same in every process: a test whose id() varies (a PID, an address, unordered set
iteration) passes serially but fails in parallel as never run. This is an accepted
limitation: an unstable ID is a bug in the test.
"""
import argparse
from collections import Counter, deque
import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import types
import unittest

if sys.version_info < (3, 11):  # Before worker_options(), which reads sys.orig_argv (3.10+).
    print(f'blocked: Python 3.11+ required; {sys.executable} is '
          f'{sys.version_info[0]}.{sys.version_info[1]}', file=sys.stderr)
    raise SystemExit(125)

# Match `python -m unittest`: package imports resolve from the selected checkout.
sys.path.insert(0, str(Path.cwd()))

# check_env.BLOCKED, by value: importing lib/ would put it on the suites' import path.
BLOCKED = 125
# Seconds workers get after SIGTERM before they are killed; run-check.py's GRACE
# leaves room for it and the scratch removal after it.
STOP_GRACE = 3


def worker_options():
    """Capture the startup prefix before discovery can change sys.argv or cwd."""
    original = sys.orig_argv
    start = len(original) - len(sys.argv)
    if (start > 0 and original[start:] == sys.argv
            and Path(sys.argv[0]).resolve() == Path(__file__).resolve()):
        return ('-B', *original[1:start])  # Before any Python -- separator.
    return ('-B',)


WORKER_OPTIONS = worker_options()


def has_spec(name):
    try:
        return importlib.util.find_spec(name) is not None
    except ModuleNotFoundError:
        return False


def missing_module(error):
    return error.name if isinstance(error, ModuleNotFoundError) else None


class Loader(unittest.TestLoader):
    """Keep missing-module names before discovery wraps errors in ImportError."""
    def __init__(self, unavailable):
        super().__init__()
        self.missing = {}
        self.unavailable = unavailable

    def _get_module_from_name(self, name):
        try:
            return super()._get_module_from_name(name)
        except ModuleNotFoundError as error:
            self.missing[name] = error.name
            raise

    def missing_dependency(self, test, module):
        if isinstance(test, unittest.loader._FailedTest):
            module = self.missing.get(test._testMethodName, module)
        return module in self.unavailable


class Result(unittest.TextTestResult):
    """Classify runtime errors without retaining their exceptions or tracebacks."""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.missing = {}

        self.started = []
        self.fixture_skips = []

    def startTest(self, test):
        self.started.append(test.id())
        super().startTest(test)

    def addSkip(self, test, reason):
        if isinstance(test, unittest.suite._ErrorHolder):  # A skipped setUpClass/setUpModule.
            self.fixture_skips.append(test.description)
        super().addSkip(test, reason)

    def addError(self, test, error):
        self.missing[id(test)] = missing_module(error[1])
        super().addError(test, error)

    def addSubTest(self, test, subtest, error):
        if error is not None:
            # Subtests compare equal. Result errors/failures retain their objects,
            # so identity keys stay unique for the lifetime of this result.
            self.missing[id(subtest)] = missing_module(error[1])
        super().addSubTest(test, subtest, error)


def failed(loader, result):
    """Failures, unexpected successes, or any error other than a declared missing dependency."""
    return bool(result.failures or result.unexpectedSuccesses or not all(
        loader.missing_dependency(test, result.missing.get(id(test))) for test, _ in result.errors))


def leaves(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from leaves(test)
        else:
            yield test


def unit_key(test):
    """A class, or the whole module when it has module fixtures, so they run once as in a serial
    run; a class with `check_parallel_split = True` opts out, accepting one module fixture per unit."""
    cls = type(test)
    if not isinstance(test, unittest.TestCase) or isinstance(test, unittest.loader._FailedTest) \
            or getattr(cls, 'check_parallel_split', False):
        return test.id()
    module = sys.modules.get(cls.__module__)
    if any(hasattr(module, name) for name in ('setUpModule', 'tearDownModule')):
        return cls.__module__
    return f'{cls.__module__}.{cls.__qualname__}'


def select(suite, wanted, unit=None):
    """The suite's own structure, keeping only tests of `unit` whose IDs remain in `wanted`
    (a Counter); the unit matters when tests in different units share an ID.

    Each level is a copy of the original suite object, so a custom suite class from load_tests
    keeps its constructor arguments and state."""
    kept = copy.copy(suite)
    kept._tests, kept._removed_tests = [], 0
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            child = select(test, wanted, unit)
            if child.countTestCases():
                kept.addTest(child)
        elif wanted[test.id()] > 0 and (unit is None or unit_key(test) == unit):
            wanted[test.id()] -= 1
            kept.addTest(test)
    return kept


HINT_DIRECTORY = ('agent-check', 'durations')


def hint_name(path):
    return hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:16] + '.json'


def hint_store():
    """A descriptor for $XDG_CACHE_HOME (else ~/.cache)/agent-check/durations, or None.

    Every directory is opened by descriptor and must belong to this user without group or
    other write access, so nobody else can plant or swap its entries, whatever its parents
    allow. Hints only order scheduling: any doubt means running without them."""
    base = os.environ.get('XDG_CACHE_HOME', '')
    fd = None
    try:
        base = Path(base) if os.path.isabs(base) else Path.home() / '.cache'
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY)
        for name in (None, *HINT_DIRECTORY):
            if name is not None:
                try:
                    os.mkdir(name, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = child
            info = os.fstat(fd)
            if info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise PermissionError(f'{base}: cache directory is not private')
        return fd
    except (OSError, RuntimeError):  # RuntimeError: no home directory to find.
        if fd is not None:
            os.close(fd)
        return None


def read_hints(path):
    fd = hint_store()
    if fd is None:
        return {}
    try:
        file = os.open(hint_name(path), os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
        with os.fdopen(file) as handle:
            hints = json.load(handle)
        return {k: float(v) for k, v in hints.items()} if isinstance(hints, dict) else {}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}
    finally:
        os.close(fd)


def write_hints(path, hints):
    fd = hint_store()
    if fd is None:
        return
    name = hint_name(path)
    temporary = f'.{name}.{os.getpid()}.{os.urandom(4).hex()}.tmp'
    try:
        file = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
        try:
            with os.fdopen(file, 'w') as handle:
                json.dump(hints, handle, sort_keys=True)
            os.replace(temporary, name, src_dir_fd=fd, dst_dir_fd=fd)
        except BaseException:
            try:
                os.unlink(temporary, dir_fd=fd)
            except OSError:
                pass
            raise
    except OSError:
        pass  # Only scheduling order depends on hints.
    finally:
        os.close(fd)


def owners(test):
    """The names unittest gives a test's class and module fixtures: `setUpClass (module.Class)`
    and `setUpModule (module)`. Taken from the class, not the ID, which is ambiguous for nested
    classes that load_tests adds."""
    cls = type(test)
    return [f'{cls.__module__}.{cls.__qualname__}', cls.__module__]


def covered(test_id, skips, names):
    """A test never started because its class or module fixture was skipped, or blocked by a
    declared missing dependency. `names` maps the unit's test IDs to owners()."""
    return any(skip.endswith(f'({owner})') for owner in names.get(test_id, ()) for skip in skips)


class Gate:
    """Writes straight through to `target` until closed, then discards."""
    def __init__(self, target):
        self.target, self.open = target, True

    def write(self, text):
        if self.open:
            self.target.write(text)
            self.target.flush()

    def flush(self):
        self.target.flush()

    def isatty(self):
        return False


class ChildRunner(unittest.TextTestRunner):
    """A unit's dots and FAIL/ERROR reports, without its own durations or Ran/OK summary:
    the parent prints one merged ranking and the only verdict, so greps cannot find a
    passing unit's OK beside an overall FAILED. Progress goes to stderr as it happens, so
    a worker that dies hard (os._exit, a signal) still leaves what it had reported."""
    def __init__(self, **kwargs):
        self.gate = Gate(sys.stderr)
        super().__init__(stream=self.gate, **kwargs)

    def _printDurations(self, result):
        pass

    def _makeResult(self):
        result = super()._makeResult()
        print_errors = result.printErrors

        def printErrors():  # Everything the runner writes after this is its own summary.
            print_errors()
            self.gate.open = False
        result.printErrors = printErrors
        return result


def run_child(loader, suite, args):
    """One scheduling unit of the rediscovered suite: keep only its IDs, report counts and started IDs."""
    spec = json.loads(Path(args.unit).read_text())
    suite = select(suite, Counter(spec['ids']), spec['unit'])
    options = {} if args.durations is None else {'durations': 0}
    result = ChildRunner(verbosity=1, resultclass=Result, **options).run(suite)
    blocked = [test.description for test, _ in result.errors if isinstance(test, unittest.suite._ErrorHolder)
               and loader.missing_dependency(test, result.missing.get(id(test)))]
    report = {'started': result.started, 'fixture_skips': result.fixture_skips + blocked,
              'failed': failed(loader, result),
              'tests_run': result.testsRun, 'failures': len(result.failures), 'errors': len(result.errors),
              'skipped': len(result.skipped), 'expected_failures': len(result.expectedFailures),
              'unexpected_successes': len(result.unexpectedSuccesses),
              'durations': [[str(name), seconds] for name, seconds in getattr(result, 'collectedDurations', [])]}
    Path(args.report).write_text(json.dumps(report))
    return 1 if report['failed'] else 0


COUNTS = ('tests_run', 'failures', 'errors', 'skipped', 'expected_failures', 'unexpected_successes')


def run_parallel(path, suite, args, jobs):
    units, names = {}, {}
    for test in leaves(suite):
        key = unit_key(test)
        units.setdefault(key, []).append(test.id())
        names.setdefault(key, {}).setdefault(test.id(), owners(test))
    hints = read_hints(path)
    known = [hints[k] / len(ids) for k, ids in units.items() if k in hints]
    per_test = sorted(known)[len(known) // 2] if known else 1.0
    order = sorted(units, key=lambda k: -hints.get(k, per_test * len(units[k])))
    # A coordinator passes --scratch so it can remove the directory after killing this process.
    try:
        scratch = Path(tempfile.mkdtemp(prefix='check-unittest-', dir=args.scratch))
    except OSError as error:
        print(f'blocked: scratch directory unusable: {error}', file=sys.stderr)
        return BLOCKED
    command = [sys.executable, *WORKER_OPTIONS, str(Path(__file__).resolve()), str(path),
               *(arg for name in args.require for arg in ('--require', name)),
               *(['--durations', str(args.durations)] if args.durations is not None else [])]
    running, done, problems = {}, {}, []
    launch_error = None  # An OSError starting a worker: the environment, not a test, failed.
    totals = Counter()
    durations = []
    started_at = time.monotonic()
    # The handler only records the signal: raising from it could strike between Popen() and
    # registering the worker, or inside stop() on a second signal, and orphan workers.
    # Ignored signals stay ignored, here and (inherited) in workers, as in a serial run.
    cancelled = []
    previous = {sig: signal.signal(sig, lambda signum, frame: cancelled.append(signum))
                for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
                if signal.getsignal(sig) != signal.SIG_IGN}
    try:
        print(f'check-unittest: {sum(map(len, units.values()))} tests in {len(units)} units, {jobs} workers',
              file=sys.stderr, flush=True)
        queue = deque(enumerate(order, 1))
        while (queue or running) and not cancelled:
            while queue and len(running) < jobs and not cancelled:
                n, key = queue.popleft()
                unit, out, err, report = (scratch / f'{n}{suffix}' for suffix in ('.unit', '.out', '.err', '.json'))
                try:
                    unit.write_text(json.dumps({'unit': key, 'ids': units[key]}))
                    with out.open('wb') as stdout, err.open('wb') as stderr:
                        process = subprocess.Popen([*command, '--unit', str(unit), '--report', str(report)],
                                                   stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr)
                except OSError as error:  # Fork EAGAIN/ENOMEM, a full scratch disk.
                    launch_error = f'{key}: could not start a worker: {error}'
                    break
                running[key] = (process, (out, err, report), time.monotonic())
            if launch_error:
                break
            finished = [key for key, (process, _, _) in running.items() if process.poll() is not None]
            if not finished:
                time.sleep(0.05)
                continue
            for key in finished:
                process, (out, err, report), began = running.pop(key)
                elapsed = time.monotonic() - began
                done[key] = elapsed
                show(out, err)
                problem = reconcile(key, units[key], process.returncode, report, totals, durations, names[key])
                if problem:
                    problems.append(problem)
                code = process.returncode
                status = 'failed' if problem or code not in (0, BLOCKED) else 'blocked' if code else 'ok'
                print(f'check-unittest: [{len(done)}/{len(units)}] {key}: {status} ({elapsed:.1f}s)',
                      file=sys.stderr, flush=True)
    finally:
        # Cancelled, a launch error, or anything escaping the loop: never leave workers behind.
        stop(running)
        replay(running)  # Workers stopped, or finished but not yet reaped: show what they reported.
        shutil.rmtree(scratch, ignore_errors=True)
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    if cancelled:  # Also a signal recorded after the loop's last check, before the restore.
        print(f'check-unittest: cancelled (signal {cancelled[0]})', file=sys.stderr)
        return 128 + cancelled[0]
    if launch_error:
        for problem in problems:
            print(f'check-unittest: {problem}', file=sys.stderr)
        print(f'check-unittest: {launch_error}', file=sys.stderr)
        if problems or totals['failed']:  # An observed failure outranks blocked.
            print('FAILED', file=sys.stderr)
            return 1
        print('BLOCKED (a worker could not be started)', file=sys.stderr)
        return BLOCKED
    write_hints(path, {**{k: v for k, v in hints.items() if k in units}, **done})
    elapsed = time.monotonic() - started_at
    separator = unittest.TextTestResult.separator2
    if args.durations is not None:  # One merged ranking, in unittest's own format.
        print(file=sys.stderr)
        unittest.TextTestRunner(stream=sys.stderr, durations=args.durations)._printDurations(
            types.SimpleNamespace(collectedDurations=durations, separator2=separator))
    for problem in problems:
        print(f'check-unittest: {problem}', file=sys.stderr)
    print(separator, file=sys.stderr)
    print(f'Ran {totals["tests_run"]} tests in {elapsed:.3f}s ({jobs} workers)\n', file=sys.stderr)
    counts = ', '.join(f"{key.replace('_', ' ')}={totals[key]}" for key in COUNTS[1:] if totals[key])
    bad = bool(problems or totals['failed'])
    if not bad and totals['blocked']:
        print(f'BLOCKED ({totals["blocked"]} units could not rediscover the suite)', file=sys.stderr)
        return BLOCKED
    print(('FAILED' if bad else 'OK') + (f' ({counts})' if counts else ''), file=sys.stderr)
    return int(bad)


def reconcile(key, ids, code, report_path, totals, durations, names):
    """Fold one child's report into the totals; describe any gap that a serial run would not have."""
    try:
        report = json.loads(report_path.read_text())
        if isinstance(report, dict) and set(report) == {'blocked'} and code == BLOCKED:
            totals['blocked'] += 1  # The worker's own classification, not just its exit status.
            return None
        counts = {name: int(report[name]) for name in COUNTS}
        report = {'failed': bool(report['failed']), 'started': [str(i) for i in report['started']],
                  'fixture_skips': [str(s) for s in report['fixture_skips']],
                  'durations': [(str(name), float(seconds)) for name, seconds in report['durations']]}
    except (OSError, ValueError, KeyError, TypeError):
        return f'{key}: worker exited {code} without a result'
    for name, value in counts.items():
        totals[name] += value
    totals['failed'] += report['failed']
    durations.extend(report['durations'])
    if code not in (0, 1) or bool(code) != report['failed']:
        return f'{key}: worker exit {code} disagrees with its result'
    expected, started = Counter(ids), Counter(report['started'])
    extra = started - expected
    missing = [test_id for test_id in (expected - started).elements()
               if not covered(test_id, report['fixture_skips'], names)]
    if extra or (missing and not report['failed']):
        return f'{key}: ran {sorted(extra.elements())[:3]} unexpectedly; never ran {missing[:3]}'
    return None


def show(out, err):
    """A worker's captured stdout and stderr, in that order."""
    sys.stdout.write(out.read_text(errors='replace'))
    sys.stdout.flush()
    sys.stderr.write(err.read_text(errors='replace'))


def replay(running):
    for key, (_, (out, err, _), _) in running.items():
        try:
            show(out, err)
        except OSError:
            continue
        print(f'check-unittest: {key}: not reconciled (cancelled)', file=sys.stderr, flush=True)


def stop(running):
    """Terminate every worker, give them STOP_GRACE together, then kill and reap the rest."""
    processes = [process for process, _, _ in running.values()]
    for process in processes:
        if process.poll() is None:
            process.terminate()
    deadline = time.monotonic() + STOP_GRACE
    for process in processes:
        try:
            process.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            break
    for process in processes:
        if process.poll() is None:
            process.kill()
    for process in processes:
        process.wait()


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('directory', type=Path)
    parser.add_argument('--require', action='append', default=[], metavar='MODULE',
                        help='declare a mandatory external import (repeatable)')
    parser.add_argument('--durations', type=int, help='show N slowest unittest cases (0 for all)')
    parser.add_argument('--jobs', type=int, default=1, help='worker processes (default 1: serial, in-process)')
    parser.add_argument('--scratch', type=Path, help='parent directory for --jobs worker files '
                        '(default: the system temporary directory)')
    parser.add_argument('--unit', help=argparse.SUPPRESS)
    parser.add_argument('--report', help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.jobs < 1:
        parser.error('--jobs must be at least 1')
    if args.durations is not None and args.durations < 0:
        parser.error('--durations must be 0 (all) or more')

    def blocked(reason):
        """A worker also writes it as its report, so the parent counts it blocked, not failed."""
        print(f'blocked: {reason}', file=sys.stderr)
        if args.unit:
            Path(args.report).write_text(json.dumps({'blocked': reason}))
        return BLOCKED

    if args.durations is not None and sys.version_info < (3, 12):
        return blocked('--durations requires Python 3.12 or newer')
    path = args.directory
    if not path.is_dir():
        return blocked(f'unittest directory missing: {path}')
    if args.jobs > 1 and args.scratch is not None and not args.scratch.is_dir():
        return blocked(f'scratch directory missing: {args.scratch}')
    unavailable = {name for name in args.require if not has_spec(name)}
    loader = Loader(unavailable)
    try:
        suite = loader.discover(str(path))
    except (ImportError, OSError) as error:
        return blocked(f'discovery unavailable: {error}')
    if args.unit:
        return run_child(loader, suite, args)
    if suite.countTestCases() == 0:
        print(f'failed: zero tests collected from {path}', file=sys.stderr)
        return 1
    # Discovery failures are test cases too: run them and all collected siblings.
    code = 0
    if args.jobs > 1:
        code = run_parallel(path, suite, args, args.jobs)
        if code not in (0, BLOCKED):
            return code  # 1, or 128 + signal when cancelled
    else:
        options = {} if args.durations is None else {'durations': args.durations}
        result = unittest.TextTestRunner(verbosity=1, resultclass=Result, **options).run(suite)
        if failed(loader, result):
            return 1
    if unavailable:
        print('blocked: mandatory test dependencies missing: ' + ', '.join(sorted(unavailable)),
              file=sys.stderr)
        return BLOCKED
    return code


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
