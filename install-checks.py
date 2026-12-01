"""Install the agent-check command, and optionally Claude's managed check guidance.

The command goes to ~/.local/bin/agent-check unless --bin-dir says otherwise. Before
agent-check became its own checkout, agent-config generated a wrapper at exactly
${XDG_DATA_HOME:-~/.local/share}/agent-config/bin/agent-check (execing
.../toolkit/run-check.sh). It would shadow the new command on PATH, so it is moved to
a backup; --rollback undoes the newest such upgrade. Anything else at either path is
a foreign command and is never replaced.
"""
import argparse
from contextlib import contextmanager, ExitStack
from dataclasses import dataclass
import errno
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import stat
import string
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / 'lib'))
import check_env  # noqa: E402
import harness_config  # noqa: E402

# Kept from agent-config so an existing managed block is recognised and replaced.
BEGIN = '<!-- agent-config:checks:start -->'
END = '<!-- agent-config:checks:end -->'
LEGACY_SUFFIX = '/toolkit/run-check.sh'
# What a destination held before an upgrade, so rollback undoes only that upgrade.
PRIOR = ('absent', 'ours', 'in_place')
# The escapes Bash's printf %q writes inside $'...', as bytes.
ANSI_C = {'a': 7, 'b': 8, 'e': 27, 'E': 27, 'f': 12, 'n': 10, 'r': 13, 't': 9, 'v': 11,
          '\\': 92, "'": 39, '"': 34}


def state_dir(home):
    return Path(home) / '.local/state/agent-check'


def record_file(home):
    return state_dir(home) / 'backups/last.json'


@contextmanager
def installer_lock(home):
    directory = state_dir(home)
    directory.mkdir(parents=True, exist_ok=True)
    fd = os.open(directory / 'installer.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'rb') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError(f'another installer is using {directory}; retry when it finishes') from error
        yield


def check_markers(old, path):
    if old.count(BEGIN) != 1 or old.count(END) != 1 or old.index(BEGIN) > old.index(END):
        raise RuntimeError(f'invalid managed check guidance markers: {path}')


def render_rule(old, path, python=None):
    text = BEGIN + '\n' + check_env.guidance(python) + END + '\n'
    if BEGIN in old or END in old:
        check_markers(old, path)
        start, end = old.index(BEGIN), old.index(END) + len(END)
        return old[:start] + text.rstrip('\n') + old[end:]
    if old:
        raise RuntimeError(f'refusing to replace unrelated check guidance: {path}')
    return text


def update_rule(home, path, previous, text):
    data = text.encode('utf-8')
    if previous is not None and data == previous.data:
        return None
    backup = None
    if previous is not None:
        backup = save_backup(state_dir(home) / 'check-guidance-backups', 'claude-checks', previous)
    with Publication() as publication:
        publication.write(path, data, previous.mode if previous else 0o600, previous)
    return backup


def install_guidance(home=None):
    """Explicitly write the Claude managed block under the installer lock."""
    home = Path(home or Path.home()).resolve()
    path = home / harness_config.CHECK_GUIDANCE
    with installer_lock(home):
        previous = read_file(path)
        old = previous.data.decode('utf-8') if previous else ''
        update_rule(home, path, previous, render_rule(old, path))
    return path


def managed_command(text):
    """The interpreter and runner recorded in the managed block's command example."""
    start, end = text.index(BEGIN), text.index(END)
    for span in re.findall(r'`([^`\n]+)`', text[start:end]):
        words = shlex.split(span)
        if len(words) >= 4 and words[1] == '-B' and words[3] == '--':
            return words[0], words[2]
    return None


def known_runner(home, runner, source):
    if not Path(runner).is_absolute():
        return False
    path = Path(runner).resolve()
    if path == (ROOT / 'run-check.py').resolve():
        return True
    if source and path == Path(source).with_suffix('.py').resolve():
        return True
    for record in reversed(load_records(home)):
        _, backup, _, _ = parse_record(record, record_file(home))
        previous_source = record.get('source')
        if previous_source is None:
            saved = read_file(backup)
            previous_source = decode_legacy(saved.data) if saved else None
        if (isinstance(previous_source, str) and previous_source.startswith('/')
                and previous_source.endswith(LEGACY_SUFFIX)
                and path == Path(previous_source).with_suffix('.py').resolve()):
            return True
    return False


def refresh_guidance(home, source):
    path = home / harness_config.CHECK_GUIDANCE
    try:
        previous = read_file(path)
        if previous is None:
            return
        old = previous.data.decode('utf-8')
        if BEGIN not in old and END not in old:
            return
        check_markers(old, path)
        command = managed_command(old)
        if command is None or not known_runner(home, command[1], source):
            raise RuntimeError('the managed block names an unrecognized runner')
        python = Path(command[0])
        if not python.is_absolute() or not python.is_file() or not os.access(python, os.X_OK):
            raise RuntimeError(f'interpreter {python} is not an absolute executable')
        backup = update_rule(home, path, previous, render_rule(old, path, str(python)))
        if backup:
            print(f'install-checks: refreshed {path} (previous version: {backup})', file=sys.stderr)
    except (RuntimeError, OSError, subprocess.CalledProcessError, ValueError) as error:
        print(f'install-checks: warning: managed guidance at {path} was not refreshed ({error}); '
              'review the rule and rerun with --guidance', file=sys.stderr)


def generate(source, target):
    """The actual wrapper generator, including its Bash quoting."""
    bash = shutil.which('bash')
    if not bash:
        raise RuntimeError('native Bash is required to install agent-check')
    subprocess.run([bash, '-c', 'source "$1"; install_bash_wrapper "$2" "$3"',
                    '_', str(ROOT / 'lib/wrapper.sh'), str(source), str(target)], check=True)


def generated(source, directory):
    """The exact bytes the generator writes for source."""
    with tempfile.TemporaryDirectory(prefix='.agent-check-', dir=directory) as temporary:
        path = Path(temporary) / 'agent-check'
        generate(source, path)
        return path.read_bytes()


def command_path(directory):
    """The agent-check entry in directory. The directory is resolved once, aliases included;
    the entry itself is not, so a symlinked command is still seen as one."""
    return Path(os.path.realpath(Path(directory).expanduser())) / 'agent-check'


def _unescape(word):
    """Bash %q's backslash form back to text; anything else is not ours."""
    out, i = [], 0
    while i < len(word):
        if word[i] == '\\' and i + 1 < len(word):
            out.append(word[i + 1])
            i += 2
        else:
            out.append(word[i])
            i += 1
    return ''.join(out)


def _unescape_ansi_c(word):
    """Bash %q's $'...' form (used for control characters) back to a path, decoded as data with
    filesystem byte semantics; None for anything %q does not write."""
    if len(word) < 3 or not word.startswith("$'") or not word.endswith("'"):
        return None
    body, out, i = word[2:-1], bytearray(), 0
    while i < len(body):
        char = body[i]
        if char == "'":
            return None
        if char != '\\':
            out += os.fsencode(char)
            i += 1
            continue
        escape = body[i + 1:i + 2]
        if escape in ANSI_C:
            out.append(ANSI_C[escape])
            i += 2
        elif escape and escape in string.octdigits:
            end = i + 1
            while end < len(body) and end < i + 4 and body[end] in string.octdigits:
                end += 1
            out.append(int(body[i + 1:end], 8) & 0xFF)
            i = end
        elif escape == 'x':
            end = i + 2
            while end < len(body) and end < i + 4 and body[end] in string.hexdigits:
                end += 1
            if end == i + 2:
                return None
            out.append(int(body[i + 2:end], 16))
            i = end
        else:
            return None
    return os.fsdecode(bytes(out))


def decode_legacy(data):
    """The legacy source named in the wrapper bytes, read as data."""
    try:
        shebang, line, *rest = data.decode().split('\n')
    except (UnicodeDecodeError, ValueError):
        return None
    if rest != [''] or not shebang.startswith('#!') or not line.startswith('exec ') or not line.endswith(' "$@"'):
        return None
    words = line[len('exec '):-len(' "$@"')]
    quoted = subprocess.run(['bash', '-c', 'printf %q "$1"', '_', shebang[2:]],
                            capture_output=True, text=True, check=True).stdout
    if not words.startswith(quoted + ' '):
        return None
    rest_word = words[len(quoted) + 1:]
    source = _unescape_ansi_c(rest_word) if rest_word.startswith("$'") else _unescape(rest_word)
    if source is None or not source.startswith('/') or not source.endswith(LEGACY_SUFFIX):
        return None
    return source


def legacy_source(target, original):
    """Recognise legacy wrappers only at agent-config's install path, byte for byte."""
    source = decode_legacy(original.data)
    return source if source is not None and generated(source, target.parent) == original.data else None


def legacy_target(home, data=None):
    return (Path(data or os.environ.get('XDG_DATA_HOME') or Path(home) / '.local/share')
            / 'agent-config/bin/agent-check')


def load_records(home):
    """The upgrade history, oldest first. The single record agent-check wrote before
    version 2 reads as a one-entry history."""
    path = record_file(home)
    if not path.exists():
        return []
    data = json.loads(path.read_text())
    if isinstance(data, dict) and 'records' not in data:
        return [data]
    if isinstance(data, dict) and data.get('version') == 2 and isinstance(data['records'], list):
        return data['records']
    raise RuntimeError(f'unreadable rollback record: {path}')


def save_records(home, records):
    """Replace the history atomically; an empty history removes the file."""
    path = record_file(home)
    if not records:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.last.json.', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as handle:
            handle.write(json.dumps({'version': 2, 'records': records}) + '\n')
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def parse_record(record, path):
    """original, backup and installed as absolute paths, plus the destination's prior state.
    agent-check's first installer recorded no state; its rollback contract was 'absent'."""
    if not isinstance(record, dict):
        raise RuntimeError(f'malformed rollback record in {path}')
    values = []
    for key in ('original', 'backup', 'installed'):
        if not isinstance(record.get(key), str):
            raise RuntimeError(f'rollback record in {path} lacks a valid {key!r}')
        values.append(Path(record[key]))
    old_prior = 'in_place' if record.get('in_place') else 'ours' if record.get('keep_installed') else 'absent'
    prior = record.get('prior', old_prior)
    if prior not in PRIOR:
        raise RuntimeError(f'rollback record in {path} has an unknown prior state {prior!r}')
    original, backup, installed = values
    if not all(value.is_absolute() for value in values):
        raise RuntimeError(f'rollback record in {path} has a relative path, written by an older installer; '
                           f'restore {backup} to {original} by hand')
    if (original == installed) != (prior == 'in_place'):
        raise RuntimeError(f'rollback record in {path} has inconsistent command paths')
    repair = record.get('repaired_mode')
    if repair is not None and (prior != 'ours' or not isinstance(repair, list) or len(repair) != 2
                               or any(type(mode) is not int or not 0 <= mode <= 0o7777 for mode in repair)):
        raise RuntimeError(f'rollback record in {path} has invalid repaired modes')
    return original, backup, installed, prior


@dataclass(frozen=True)
class FileState:
    data: bytes
    mode: int
    identity: tuple[int, int]


def identity(info):
    return info.st_dev, info.st_ino


@contextmanager
def open_regular(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise RuntimeError(f'refusing to change a symlink: {path}') from error
        raise
    with os.fdopen(fd, 'rb') as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise RuntimeError(f'not a regular file: {path}')
        yield handle


def snapshot(handle):
    info = os.fstat(handle.fileno())
    return FileState(handle.read(), stat.S_IMODE(info.st_mode), identity(info))


def read_file(path):
    try:
        with open_regular(path) as handle:
            return snapshot(handle)
    except FileNotFoundError:
        return None


def require_current(path, expected):
    if read_file(path) != expected:
        raise RuntimeError(f'{path} changed during install or rollback')


def change_mode(path, previous, mode):
    with open_regular(path) as handle:
        if snapshot(handle) != previous:
            raise RuntimeError(f'{path} changed before its mode could be updated')
        os.fchmod(handle.fileno(), mode)


def save_backup(directory, prefix, saved):
    directory.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f'{prefix}.{time.strftime("%Y%m%dT%H%M%S")}.', dir=directory)
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(saved.data)
            handle.flush()
            os.fchmod(handle.fileno(), saved.mode)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise
    return Path(name)


def rename_no_replace(source, target):
    """Linux no-clobber rename. On older Android the libc entry point is absent."""
    try:
        import ctypes
    except ImportError as error:
        raise OSError(errno.ENOSYS, os.strerror(errno.ENOSYS)) from error
    libc = ctypes.CDLL(None, use_errno=True)
    rename = getattr(libc, 'renameat2', None)
    if rename is None:
        raise OSError(errno.ENOSYS, os.strerror(errno.ENOSYS))
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    at_fdcwd, no_replace = -100, 1
    if rename(at_fdcwd, os.fsencode(source), at_fdcwd, os.fsencode(target), no_replace):
        number = ctypes.get_errno()
        raise OSError(number, os.strerror(number), target)


# Some filesystems or Android policies permit creating files but disallow links or flagged renames.
UNSUPPORTED_PUBLICATION = {errno.ENOSYS, errno.ENOTSUP, errno.EINVAL, errno.EPERM, errno.EACCES}


class Publication(ExitStack):
    """Keep published inode identities live until the mutation and any recovery finish."""

    identity = None

    def owns(self, path):
        try:
            return self.identity is not None and identity(path.lstat()) == self.identity
        except FileNotFoundError:
            return False

    def write(self, target, data, mode, previous=None):
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='.agent-check-', dir=target.parent) as temporary:
            staged = Path(temporary) / target.name
            staged.write_bytes(data)
            handle = self.enter_context(staged.open('rb'))
            self.identity = identity(os.fstat(handle.fileno()))
            staged.chmod(mode)
            if previous is not None:
                require_current(target, previous)
                os.replace(staged, target)
                return
            self.publish_new(staged, target, data, mode)

    def publish_new(self, staged, target, data, mode):
        for operation in (getattr(os, 'link', None), rename_no_replace):
            if operation is None:
                continue
            try:
                operation(staged, target)
                return
            except OSError as error:
                if error.errno not in UNSUPPORTED_PUBLICATION:
                    raise
        self.reserve(target, data, mode)

    def reserve(self, target, data, mode):
        """Keep the reserved name non-executable until it holds the complete file."""
        self.identity = None
        try:
            # Ctrl-C can be delivered right after open returns. First record the inode we own.
            mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})
            try:
                fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600)
                writer = [fd]  # Closed exactly once: below, or by the stack on an error.
                self.callback(lambda: writer and os.close(writer.pop()))
                self.identity = identity(os.fstat(fd))
            finally:
                signal.pthread_sigmask(signal.SIG_SETMASK, mask)
            with os.fdopen(fd, 'wb', closefd=False) as handle:
                handle.write(data)
                handle.flush()
                os.fchmod(handle.fileno(), mode)
            # Hold the inode through a read-only descriptor instead: Linux refuses to execute a
            # file that is still open for writing (ETXTBSY), and the installer runs it next.
            held = os.open(target, os.O_RDONLY | os.O_NOFOLLOW)
            self.callback(os.close, held)
            if identity(os.fstat(held)) != self.identity:
                raise RuntimeError(f'{target} changed during publication')
            os.close(writer.pop())
        except BaseException:
            if self.owns(target):
                target.unlink(missing_ok=True)
            raise


def on_path(directory):
    path = os.environ.get('PATH', os.defpath)
    return any(os.path.realpath(os.path.expanduser(entry or '.')) == str(directory)
               for entry in path.split(os.pathsep))


def install(home=None, bin_dir=None, data=None, *, refresh=True):
    home = Path(home or Path.home()).resolve()
    default = command_path(home / '.local/bin')
    target = command_path(bin_dir) if bin_dir else default
    legacy = command_path(legacy_target(home, data).parent)
    with installer_lock(home):
        source = _install(home, target, legacy)
        if refresh and target in (default, legacy):
            refresh_guidance(home, source)
        if not on_path(target.parent):
            print(f'install-checks: warning: {target.parent} is not on PATH', file=sys.stderr)
            if target != legacy and read_file(legacy) is not None:
                print(f'install-checks: kept {legacy} so a command stays available; add '
                      f'{target.parent} to PATH and rerun to finish the upgrade', file=sys.stderr)
    return target


def smoke(target):
    """Run one trivial check through the installed command: it must start and keep the exit status."""
    bash = shutil.which('bash')
    with tempfile.TemporaryDirectory(prefix='agent-check-smoke-') as cwd:
        try:
            result = subprocess.run([str(target), '--timeout', '60', '--', bash, '-c', 'exit 7'],
                                    cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                    errors='replace', timeout=90)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise RuntimeError(f'installed command {target} could not run a check: {error}') from None
    if result.returncode != 7:
        detail = (result.stderr.strip().splitlines() or [f'exit {result.returncode}'])[-1]
        raise RuntimeError(f'installed command {target} could not run a check ({detail})')


def _install(home, target, legacy):
    target.parent.mkdir(parents=True, exist_ok=True)
    wanted = generated(ROOT / 'run-check.sh', target.parent)
    in_place = target == legacy
    previous = read_file(target)
    original = previous if in_place else read_file(legacy)
    source = None
    if original is not None and original.data != wanted:
        source = legacy_source(legacy, original)
        if source is None:
            raise RuntimeError(f'refusing to move an unrelated command: {legacy}')
    if previous is None:
        prior = 'absent'
    elif previous.data == wanted:
        prior = 'ours'
    elif in_place:
        prior = 'in_place'
    else:
        raise RuntimeError(f'refusing to replace an unrelated command: {target}')

    mode = None
    if prior == 'ours' and not os.access(target, os.X_OK):
        mode = previous.mode | stat.S_IXUSR
    with Publication() as publication:
        # Moving the old command aside while the new one is off PATH would leave none to run.
        retire = prior == 'in_place' or (not in_place and original is not None and on_path(target.parent))
        if not retire:
            records = load_records(home)
            try:
                install_command(publication, target, wanted, prior, previous, mode)
                smoke(target)
            except BaseException as error:
                recover(home, records, publication, target, previous, legacy, read_file(legacy), mode, error)
                raise
            return source

        records = load_records(home)
        backup = save_backup(record_file(home).parent, 'agent-check', original)
        record = {'original': str(legacy), 'backup': str(backup), 'installed': str(target), 'prior': prior}
        if mode is not None:
            record['repaired_mode'] = [previous.mode, mode]
        if source is not None:
            record['source'] = source
        try:
            # Record the recovery state before touching either live command.
            save_records(home, records + [record])
            install_command(publication, target, wanted, prior, previous, mode)
            smoke(target)
            if not in_place:
                require_current(legacy, original)
                legacy.unlink()
        except BaseException as error:
            recover(home, records, publication, target, previous, legacy, original, mode, error)
            raise
    return source


def install_command(publication, target, wanted, prior, previous, mode):
    if prior == 'ours':
        if mode is not None:
            change_mode(target, previous, mode)
        expected = previous.identity
    else:
        publication.write(target, wanted, 0o755, previous)
        expected = publication.identity
    installed = read_file(target)
    if (installed is None or installed.identity != expected or installed.data != wanted
            or not os.access(target, os.X_OK)):
        raise RuntimeError(f'installed command is not executable or changed during publication: {target}')


def recover(home, records, publication, target, previous, legacy, original, mode, error):
    """Undo changes we own before retirement. Keep the record if restoration cannot finish."""
    try:
        if target != legacy and read_file(legacy) != original:
            # The unlink may have completed before an interrupt was raised. Keep the new
            # command and its rollback data. An unexpected new original is a conflict too.
            return
        if isinstance(error, FileExistsError) and previous is None and not publication.owns(target):
            save_records(home, records)
            return
        installed = read_file(target)
        if publication.owns(target):
            if previous is None:
                target.unlink()
            else:
                with Publication() as restored:
                    restored.write(target, previous.data, previous.mode, installed)
        elif mode is not None and installed == FileState(previous.data, mode, previous.identity):
            change_mode(target, installed, previous.mode)
        elif installed != previous:
            return
        save_records(home, records)
    except BaseException:
        pass


def rollback(home=None, bin_dir=None):
    """Undo the newest upgrade after validating both command paths and the saved wrapper."""
    home = Path(home or Path.home()).resolve()
    with installer_lock(home):
        return _rollback(home, bin_dir)


def _rollback(home, bin_dir):
    records = load_records(home)
    if not records:
        raise RuntimeError(f'nothing to roll back: {record_file(home)} is missing')
    record = records[-1]
    original, backup, installed, prior = parse_record(record, record_file(home))
    if bin_dir is not None and command_path(bin_dir) != installed:
        raise RuntimeError(f'--bin-dir {bin_dir} does not match the newest recorded upgrade, {installed}')
    current = read_file(original)
    replacement = current if original == installed else read_file(installed)
    saved = read_file(backup)
    if saved is None:
        raise RuntimeError(f'backup missing: {backup}')
    restored = current is not None and (current.data, current.mode) == (saved.data, saved.mode)

    if original != installed and current is not None and not restored:
        raise RuntimeError(f'refusing to overwrite {original}: it changed since the upgrade; '
                           'move it aside and rerun --rollback')
    if replacement is not None and not (original == installed and restored):
        if replacement.data != generated(ROOT / 'run-check.sh', installed.parent):
            raise RuntimeError(f'refusing to change an unrelated command: {installed}; '
                               'move it aside and rerun --rollback')
    if prior == 'ours' and replacement is None:
        raise RuntimeError(f'refusing to roll back: {installed}, present before the upgrade, is missing')

    if not restored:
        with Publication() as publication:
            publication.write(original, saved.data, saved.mode, current)
    if prior == 'absent' and replacement is not None:
        require_current(installed, replacement)
        installed.unlink()
    repair = record.get('repaired_mode')
    if repair is not None and replacement.mode == repair[1]:
        change_mode(installed, replacement, repair[0])
    save_records(home, records[:-1])
    return original


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--bin-dir', help='directory for the agent-check command (default ~/.local/bin); '
                        'with --rollback, the directory the newest upgrade must have used')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--guidance', action='store_true',
                      help='install guidance after the explicit CHECK_CAPTURE live gate has passed')
    mode.add_argument('--rollback', action='store_true',
                      help='undo the newest upgrade: restore the agent-config wrapper it moved aside')
    args = parser.parse_args()
    try:
        if args.rollback:
            print(f'restored {rollback(bin_dir=args.bin_dir)}')
        else:
            print(install(bin_dir=args.bin_dir, refresh=not args.guidance))
            if args.guidance:
                print(install_guidance())
    except (RuntimeError, OSError, subprocess.CalledProcessError, ValueError, KeyError) as error:
        print(f'install-checks: {error}', file=sys.stderr)
        raise SystemExit(1)
