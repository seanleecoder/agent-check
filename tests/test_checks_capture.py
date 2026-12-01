"""Opt-in native instruction captures on loopback, using only synthetic login data."""
import http.server
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
import check_env  # noqa: E402
import harness_config  # noqa: E402
import procgroup  # noqa: E402


@unittest.skipUnless(os.environ.get('CHECK_CAPTURE') == '1',
                     'native instruction capture: set CHECK_CAPTURE=1')
class GuidanceCapture(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='checks-capture-')
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name)
        self.repo = self.home / 'project'
        self.repo.mkdir()
        self.rule = self.home / harness_config.CHECK_GUIDANCE
        self.rule.parent.mkdir(parents=True)
        self.rule.write_text('Keep CHECK_GUIDANCE_SENTINEL_51 in context.\n')
        (self.home / '.claude/CLAUDE.md').write_text('Keep USER_MEMORY_SENTINEL_82 in context.\n')
        (self.repo / 'CLAUDE.md').write_text('Keep PROJECT_MEMORY_SENTINEL_39 in context.\n')
        (self.home / '.codex').mkdir()
        (self.home / '.codex/AGENTS.md').write_text('Keep CODEX_GUIDANCE_SENTINEL_73 in context.\n')
        self.bodies = []
        bodies = self.bodies

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                bodies.append(self.rfile.read(int(self.headers.get('Content-Length', 0))).decode())
                # No model call or real credentials: the request itself is the evidence.
                self.send_response(400)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(b'{"type":"error","error":{"type":"invalid_request_error",'
                                 b'"message":"local capture complete"}}')

            def do_GET(self):
                self.send_response(404)
                self.end_headers()

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f'http://127.0.0.1:{self.server.server_port}'
        self.env = {**harness_config.base_env(), 'HOME': str(self.home),
                    'NO_PROXY': '127.0.0.1,localhost', 'ENABLE_CLAUDEAI_MCP_SERVERS': 'false',
                    'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC': '1',
                    'ANTHROPIC_API_KEY': 'synthetic-loopback-only', 'ANTHROPIC_BASE_URL': self.base}

    def capture(self, command, env):
        self.bodies.clear()
        result = procgroup.run(command, input='Acknowledge only.', text=True,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               cwd=self.repo, env=env, timeout=40)
        self.assertTrue(self.bodies, f'no native request captured (exit {result.returncode}): {result.stderr}')
        self.assertNotEqual(result.returncode, 0, 'capture endpoint deliberately rejects every request')
        return '\n'.join(self.bodies)

    def test_claude_writer_exclusions_keep_other_instructions(self):
        self.assertTrue(shutil.which('claude'), 'Claude must be installed for this opt-in gate')
        # A writer that excludes the check rule, with user settings only or with project settings too.
        for name, exclude, user_only in [('interactive', False, False),
                                          ('user-settings writer', True, True), ('project writer', True, False)]:
            with self.subTest(profile=name), mock.patch.dict(os.environ, HOME=str(self.home)):
                settings = harness_config.claude_settings(exclude_check_guidance=exclude)
                command = ['claude', '--print', *harness_config.CLAUDE_FLAGS,
                           '--model', 'sonnet', '--tools', '', '--strict-mcp-config',
                           '--mcp-config', '{"mcpServers":{}}', '--disable-slash-commands',
                           '--no-session-persistence', '--settings', json.dumps(settings)]
                if user_only:
                    command += ['--setting-sources', 'user']
                command, env = check_env.command(command, self.repo, self.env)
                body = self.capture(command, env)
                self.assertEqual('CHECK_GUIDANCE_SENTINEL_51' in body, not exclude)
                self.assertIn('USER_MEMORY_SENTINEL_82', body)
                self.assertEqual('PROJECT_MEMORY_SENTINEL_39' in body, not user_only)

    def test_codex_global_guidance_and_private_writer_home(self):
        self.assertTrue(shutil.which('codex'), 'Codex must be installed for this opt-in gate')
        for name, ignore, private in [('control', False, False),
                                      ('consensus', True, False), ('writer', True, True)]:
            with self.subTest(profile=name):
                home = self.home / ('private-codex' if private else '.codex')
                home.mkdir(exist_ok=True)
                provider = (f'model_providers.capture={{name="capture",base_url="{self.base}/v1",'
                            'wire_api="responses",request_max_retries=0,stream_max_retries=0}')
                command = ['codex', 'exec', '--ignore-user-config', '--skip-git-repo-check',
                           '--json', '-c', 'model_provider="capture"', '-c', provider,
                           '-c', 'model="gpt-6.1-sol"', '--disable', 'hooks', '--disable', 'apps',
                           '--disable', 'plugins']
                if ignore:
                    command += ['--ignore-rules']
                env = {**harness_config.base_env(), 'HOME': str(self.home),
                       'CODEX_HOME': str(home), 'NO_PROXY': '127.0.0.1,localhost'}
                body = self.capture([*command, '-'], env)
                # Observed 0.163: --ignore-rules does NOT remove global AGENTS.md.
                self.assertEqual('CODEX_GUIDANCE_SENTINEL_73' in body, not private)


if __name__ == '__main__':
    unittest.main()
