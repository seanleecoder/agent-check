"""The lib/ contract other checkouts rely on: layout, capability line, and each helper's behaviour."""
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
import check_env  # noqa: E402
import config_edit  # noqa: E402
import harness_config  # noqa: E402

LIBRARY = ('check_env', 'check_run', 'procgroup', 'harness_config', 'config_edit')


class Layout(unittest.TestCase):
    def test_consumers_find_the_documented_files(self):
        """Consumers import lib/<name>.py by path and label provenance with these names."""
        for name in LIBRARY:
            self.assertTrue((ROOT / 'lib' / f'{name}.py').is_file(), name)
            self.assertNotIn(name, sys.stdlib_module_names)
        self.assertTrue((ROOT / 'check-guidance.md.in').is_file())
        self.assertEqual(check_env.GUIDANCE_TEMPLATE, ROOT / 'check-guidance.md.in')

    def test_installer_capability_line(self):
        """agent-config's installer probes this exact line before relying on the refresh."""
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


class HarnessConfig(unittest.TestCase):
    def test_environment_has_only_platform_keys_and_explicit_extras(self):
        inherited = {key: key for key in harness_config.ENV_ALLOWLIST}
        inherited.update(BUN_OPTIONS='--preload planted', ANTHROPIC_API_KEY='planted',
                         EXTRA_TOKEN='planted', ENABLE_CLAUDEAI_MCP_SERVERS='true')
        with mock.patch.dict(os.environ, inherited, clear=True):
            self.assertEqual(harness_config.base_env(), {key: key for key in harness_config.ENV_ALLOWLIST})
            self.assertEqual(harness_config.base_env('EXTRA_TOKEN', 'UNSET'),
                             {**{key: key for key in harness_config.ENV_ALLOWLIST}, 'EXTRA_TOKEN': 'planted'})
            env = harness_config.claude_env(ENABLE_CLAUDEAI_MCP_SERVERS='false')
        self.assertEqual(set(env), {*harness_config.ENV_ALLOWLIST, 'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC',
                                    'ENABLE_CLAUDEAI_MCP_SERVERS'})
        self.assertEqual(env['CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC'], '1')
        self.assertEqual(env['ENABLE_CLAUDEAI_MCP_SERVERS'], 'false')

    def test_settings_are_fresh_and_preserve_explicit_permissions(self):
        settings = harness_config.claude_settings(permissions={'deny': ['write']})
        self.assertEqual(settings, {'disableAllHooks': True, 'autoMemoryEnabled': False,
                                    'permissions': {'deny': ['write']}})
        settings['disableAllHooks'] = False
        self.assertTrue(harness_config.claude_settings()['disableAllHooks'])

    def test_guidance_exclusion_names_the_rule_and_its_target(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, HOME=directory):
            rule = Path(directory) / harness_config.CHECK_GUIDANCE
            rule.parent.mkdir(parents=True)
            target = Path(directory) / 'canonical-guidance.md'
            target.touch()
            rule.symlink_to(target)
            settings = harness_config.claude_settings(exclude_check_guidance=True,
                                                      claudeMdExcludes=['existing'], permissions={'deny': ['write']})
            self.assertEqual(settings['claudeMdExcludes'], ['existing', str(rule), str(target.resolve())])
            self.assertEqual(settings['permissions'], {'deny': ['write']})
            self.assertNotIn('claudeMdExcludes', harness_config.claude_settings())


class ConfigEdit(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.backups = self.root / 'backups'

    def test_json_object_refuses_anything_but_an_object(self):
        self.assertEqual(config_edit.json_object(''), {})
        self.assertEqual(config_edit.json_object(' \n'), {})
        self.assertEqual(config_edit.json_object('{"a": 1}'), {'a': 1})
        for text in ('[]', '1', '"text"', '{broken'):
            with self.subTest(text), self.assertRaises(ValueError):
                config_edit.json_object(text)

    def test_toml_and_table_headers(self):
        self.assertEqual(config_edit.toml().loads('a = 1'), {'a': 1})
        for line in ('[table]', '  [[array]]  ', '[a.b] # comment'):
            self.assertTrue(config_edit.TABLE.match(line), line)
        for line in ('key = "[x]"', '# [commented]', 'value = 1'):
            self.assertFalse(config_edit.TABLE.match(line), line)

    def test_unchanged_text_writes_nothing(self):
        path = self.root / 'config.json'
        self.assertFalse(config_edit.write(path, '', '', self.backups, 'label'))
        self.assertFalse(path.exists())
        self.assertFalse(self.backups.exists())

    def test_a_new_file_is_private_and_needs_no_backup(self):
        path = self.root / 'nested/config.json'
        self.assertTrue(config_edit.write(path, '', '{}\n', self.backups, 'label'))
        self.assertEqual(path.read_text(), '{}\n')
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertFalse(self.backups.exists())

    def test_an_existing_file_is_backed_up_and_keeps_its_mode(self):
        path = self.root / 'config.toml'
        path.write_text('old = 1\n')
        path.chmod(0o640)
        self.assertTrue(config_edit.write(path, 'old = 1\n', 'new = 2\n', self.backups, 'label'))
        self.assertEqual(path.read_text(), 'new = 2\n')
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)
        [backup] = self.backups.iterdir()
        self.assertTrue(backup.name.startswith('label-') and backup.name.endswith('.toml'))
        self.assertEqual(backup.read_text(), 'old = 1\n')

    def test_a_symlinked_config_is_written_where_it_points(self):
        target = self.root / 'dotfiles/config.json'
        target.parent.mkdir()
        target.write_text('{}')
        link = self.root / 'config.json'
        link.symlink_to(target)
        config_edit.write(link, '{}', '{"a": 1}', self.backups, 'label')
        self.assertTrue(link.is_symlink())
        self.assertEqual(target.read_text(), '{"a": 1}')

    def test_a_failed_replace_leaves_the_file_and_no_temporary(self):
        path = self.root / 'config.json'
        path.write_text('{}')
        with mock.patch.object(config_edit.os, 'replace', side_effect=OSError('planted')), \
                self.assertRaises(OSError):
            config_edit.write(path, '{}', '{"a": 1}', self.backups, 'label')
        self.assertEqual(path.read_text(), '{}')
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ['backups', 'config.json'])


if __name__ == '__main__':
    unittest.main()
