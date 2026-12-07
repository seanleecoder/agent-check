"""The lib/ contract other checkouts rely on: layout, capability line, and each module's behaviour."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
import check_env  # noqa: E402

LIBRARY = ('check_env', 'check_run', 'procgroup')


class Layout(unittest.TestCase):
    def test_consumers_find_the_documented_files(self):
        """Consumers import lib/<name>.py by path and label provenance with these names."""
        self.assertEqual(sorted(p.stem for p in (ROOT / 'lib').glob('*.py')), sorted(LIBRARY))
        for name in LIBRARY:
            self.assertTrue((ROOT / 'lib' / f'{name}.py').is_file(), name)
            self.assertNotIn(name, sys.stdlib_module_names)
        self.assertTrue((ROOT / 'check-guidance.md.in').is_file())
        self.assertEqual(check_env.GUIDANCE_TEMPLATE, ROOT / 'check-guidance.md.in')

    def test_installer_capability_line(self):
        """Other installers that manage the same guidance probe this exact line before relying on it."""
        self.assertIn('refresh-managed-guidance', (ROOT / 'INSTALLER_CAPABILITIES').read_text().split('\n'))

    def test_each_module_imports_alone_under_isolated_startup(self):
        for name in LIBRARY:
            with self.subTest(name), tempfile.TemporaryDirectory() as cwd:
                code = f'import sys; sys.path.insert(0, {str(ROOT / "lib")!r}); import {name}'
                result = subprocess.run([sys.executable, '-B', '-I', '-c', code], cwd=cwd,
                                        capture_output=True, text=True, timeout=20)
                self.assertEqual(result.returncode, 0, result.stderr)


class CheckEnv(unittest.TestCase):
    def test_check_command_and_guidance_name_this_runner_once(self):
        command = check_env.check_command('/opt/python3')
        self.assertEqual(command, f"/opt/python3 -B {ROOT / 'run-check.py'}")
        text = check_env.guidance('/opt/python3')
        self.assertEqual(text.count(command), 1)
        self.assertNotIn('__CHECK_COMMAND__', text)

    def test_guidance_is_platform_neutral_and_declares_blocked_before_the_delimiter(self):
        text = check_env.guidance('/opt/python3')
        self.assertTrue(text.split('\n\n')[1].startswith('When executing lint, tests, typechecks or builds, run'))
        self.assertIn('`--blocked-exit CODE` before `--`', text)
        self.assertIn('On Termux it also', text)

    def test_guidance_path_is_the_installers(self):
        self.assertEqual(check_env.CHECK_GUIDANCE, '.claude/rules/agent-checks.md')

    def test_status_names(self):
        self.assertEqual(check_env.status(0), 'passed')
        self.assertEqual(check_env.status(125), 'failed')
        self.assertEqual(check_env.status(125, check_env.BLOCKED), 'blocked')
        self.assertEqual(check_env.status(1, check_env.BLOCKED), 'failed')


class CheckRun(unittest.TestCase):
    def probe(self, code):
        header = f'import sys\nsys.path.insert(0, {str(ROOT / "lib")!r})\nimport check_run\n'
        return subprocess.run([sys.executable, '-B', '-I', '-c', header + code],
                              capture_output=True, text=True, timeout=60)

    def test_nested_run_maps_blocked_and_propagates_cancellation(self):
        result = self.probe(
            'import os, signal, sys, threading\n'
            'code = check_run.run([sys.executable, "-c", "raise SystemExit(125)"], nested=True)\n'
            'assert code == 125, code\n'
            'threading.Timer(1, os.kill, (os.getpid(), signal.SIGTERM)).start()\n'
            'try:\n'
            '    check_run.run([sys.executable, "-c", "import time; time.sleep(30)"], nested=True)\n'
            'except check_run.Cancelled as error:\n'
            '    print("cancelled", error.signum)\n')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('agent-check: blocked (exit 125)', result.stderr)
        self.assertIn(f'cancelled {int(__import__("signal").SIGTERM)}', result.stdout)

    def test_top_level_cancellation_is_a_result(self):
        result = self.probe(
            'import os, signal, sys, threading\n'
            'threading.Timer(1, os.kill, (os.getpid(), signal.SIGTERM)).start()\n'
            'print(check_run.run([sys.executable, "-c", "import time; time.sleep(30)"]))\n')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), str(128 + int(__import__('signal').SIGTERM)))


if __name__ == '__main__':
    unittest.main()
