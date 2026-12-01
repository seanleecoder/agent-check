"""Opt-in: the guidance rule install-checks.py writes reaches Claude Code.

Loopback only, with synthetic login data: Claude's first request goes to a local server
that records it and answers with an error, so nothing reaches a model. Which other tools
exclude the rule is their own policy and tested where it lives.
"""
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

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
import check_env  # noqa: E402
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
        self.bodies = []
        bodies = self.bodies

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                bodies.append(self.rfile.read(int(self.headers.get('Content-Length', 0))).decode())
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
        base = f'http://127.0.0.1:{self.server.server_port}'
        self.env = {key: os.environ[key] for key in ('PATH', 'PREFIX', 'TMPDIR', 'LANG', 'USER', 'ANDROID_ROOT',
                                                       'ANDROID_DATA', 'LD_LIBRARY_PATH', 'SSL_CERT_FILE',
                                                       'SSL_CERT_DIR') if key in os.environ}
        self.env.update(HOME=str(self.home), NO_PROXY='127.0.0.1,localhost', ENABLE_CLAUDEAI_MCP_SERVERS='false',
                        CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC='1', ANTHROPIC_API_KEY='synthetic-loopback-only',
                        ANTHROPIC_BASE_URL=base)

    def capture(self):
        self.bodies.clear()
        settings = {'disableAllHooks': True, 'autoMemoryEnabled': False}
        command = ['claude', '--print', '--permission-mode', 'dontAsk', '--no-chrome', '--model', 'sonnet',
                   '--tools', '', '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}',
                   '--disable-slash-commands', '--no-session-persistence', '--settings', json.dumps(settings)]
        command, env = check_env.command(command, self.repo, self.env)
        result = procgroup.run(command, input='Acknowledge only.', text=True, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, cwd=self.repo, env=env, timeout=40)
        self.assertTrue(self.bodies, f'no native request captured (exit {result.returncode}): {result.stderr}')
        self.assertNotEqual(result.returncode, 0, 'capture endpoint deliberately rejects every request')
        return '\n'.join(self.bodies)

    def test_installed_guidance_reaches_claude(self):
        self.assertTrue(shutil.which('claude'), 'Claude must be installed for this opt-in gate')
        # Distinctive rendered text: the command line naming this checkout's runner.
        marker = check_env.check_command(sys.executable)
        self.assertNotIn(marker, self.capture())  # Control: no rule, no guidance.
        installed = subprocess.run([sys.executable, '-B', str(ROOT / 'install-checks.py'), '--guidance',
                                    '--bin-dir', str(self.home / 'bin')],
                                   env={**self.env, 'PATH': f'{self.home / "bin"}{os.pathsep}{self.env["PATH"]}'},
                                   capture_output=True, text=True, timeout=120)
        self.assertEqual(installed.returncode, 0, installed.stderr)
        self.assertIn(marker, (self.home / check_env.CHECK_GUIDANCE).read_text())
        self.assertIn(marker, self.capture())


if __name__ == '__main__':
    unittest.main()
