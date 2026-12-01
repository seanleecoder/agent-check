"""Common platform environment and minimal headless-Claude defaults.

Tool access, settings discovery, session persistence and slash commands are caller
policy. In particular, a caller that needs project settings must not pass
--setting-sources user. Non-Claude harnesses may use base_env, never Claude's
overlay implicitly.
"""
import os
from pathlib import Path

ENV_ALLOWLIST = ('HOME', 'PATH', 'PREFIX', 'TMPDIR', 'LANG', 'USER', 'ANDROID_ROOT', 'ANDROID_DATA',
                 'LD_LIBRARY_PATH', 'SSL_CERT_FILE', 'SSL_CERT_DIR')
CLAUDE_FLAGS = ('--permission-mode', 'dontAsk', '--no-chrome')
# Relative to HOME: install-checks.py writes it, writers without Bash exclude it.
CHECK_GUIDANCE = '.claude/rules/agent-checks.md'  # Kept until consumers read check_env.CHECK_GUIDANCE.


def base_env(*passthrough, **extra):
    """The allowlist plus any passthrough keys that are set, then explicit extras."""
    return {**{key: os.environ[key] for key in (*ENV_ALLOWLIST, *passthrough) if key in os.environ}, **extra}


def claude_env(**extra):
    return base_env(CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC='1', **extra)


def claude_settings(*, exclude_check_guidance=False, **extra):
    if exclude_check_guidance:
        rule = Path.home() / CHECK_GUIDANCE
        extra['claudeMdExcludes'] = list(dict.fromkeys([
            *extra.get('claudeMdExcludes', []), str(rule), str(rule.resolve()),
        ]))
    return {'disableAllHooks': True, 'autoMemoryEnabled': False, **extra}
