"""Install the agent-check command, and optionally Claude Code's managed check guidance.

The command goes to ~/.local/bin/agent-check unless --bin-dir says otherwise. It is a
two-line wrapper naming this device's Bash and this checkout's run-check.sh. An existing
file there is replaced only if it is that same wrapper; anything else is refused. The new
command must run one trivial check before the install reports success; otherwise what this
attempt changed is undone.
"""
import argparse
from contextlib import contextmanager, ExitStack
from dataclasses import dataclass
import errno
import fcntl
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time

if sys.version_info < (3, 11):  # The guidance names this interpreter: it must run agent-check.
    print(f'install-checks: Python 3.11+ required; {sys.executable} is '
          f'{sys.version_info[0]}.{sys.version_info[1]}. Run this installer with python3.11 or newer.',
          file=sys.stderr)
    raise SystemExit(1)

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / 'lib'))
import check_env  # noqa: E402

# The guidance block's markers, named after the toolkit agent-check came from; existing
# blocks carry them.
BEGIN = '<!-- agent-config:checks:start -->'
END = '<!-- agent-config:checks:end -->'


def state_dir(home):
    return Path(home) / '.local/state/agent-check'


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
    path = home / check_env.CHECK_GUIDANCE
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


def refresh_guidance(home):
    """Re-render an existing managed block that names this checkout's runner."""
    path = home / check_env.CHECK_GUIDANCE
    try:
        previous = read_file(path)
        if previous is None:
            return
        old = previous.data.decode('utf-8')
        if BEGIN not in old and END not in old:
            return
        check_markers(old, path)
        command = managed_command(old)
        if command is None or Path(command[1]).resolve() != (ROOT / 'run-check.py').resolve() \
                or not Path(command[1]).is_absolute():
            raise RuntimeError('the managed block names another runner')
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
        raise RuntimeError(f'{path} changed during install')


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


def install(home=None, bin_dir=None, *, refresh=True):
    home = Path(home or Path.home()).resolve()
    default = command_path(home / '.local/bin')
    target = command_path(bin_dir) if bin_dir else default
    with installer_lock(home):
        _install(target)
        if refresh and target == default:
            refresh_guidance(home)
        if not on_path(target.parent):
            print(f'install-checks: warning: {target.parent} is not on PATH', file=sys.stderr)
        else:
            found = shutil.which('agent-check')
            if found and os.path.realpath(found) != os.path.realpath(target):
                print(f'install-checks: warning: {found} comes before {target} on PATH, so '
                      '`agent-check` runs that one; remove it if it is an old copy', file=sys.stderr)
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


def _install(target):
    target.parent.mkdir(parents=True, exist_ok=True)
    wanted = generated(ROOT / 'run-check.sh', target.parent)
    previous = read_file(target)
    if previous is not None and previous.data != wanted:
        raise RuntimeError(f'refusing to replace an unrelated command: {target}')
    mode = None
    if previous is not None and not os.access(target, os.X_OK):
        mode = previous.mode | stat.S_IXUSR
    with Publication() as publication:
        try:
            install_command(publication, target, wanted, previous, mode)
            smoke(target)
        except BaseException as error:
            recover(publication, target, previous, mode, error)
            raise


def install_command(publication, target, wanted, previous, mode):
    if previous is not None:  # Already this wrapper: at most its execute bit needs repair.
        if mode is not None:
            change_mode(target, previous, mode)
        expected = previous.identity
    else:
        publication.write(target, wanted, 0o755)
        expected = publication.identity
    installed = read_file(target)
    if (installed is None or installed.identity != expected or installed.data != wanted
            or not os.access(target, os.X_OK)):
        raise RuntimeError(f'installed command is not executable or changed during publication: {target}')


def recover(publication, target, previous, mode, error):
    """Undo what this attempt changed: remove a command it created, restore a mode it repaired."""
    try:
        if isinstance(error, FileExistsError) and previous is None and not publication.owns(target):
            return  # Someone else created it meanwhile: theirs.
        installed = read_file(target)
        if publication.owns(target):
            target.unlink()
        elif mode is not None and installed == FileState(previous.data, mode, previous.identity):
            change_mode(target, installed, previous.mode)
    except BaseException:
        pass


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--bin-dir', help='directory for the agent-check command (default ~/.local/bin)')
    parser.add_argument('--guidance', action='store_true',
                        help="also write Claude Code's managed check guidance (~/.claude/rules/agent-checks.md)")
    args = parser.parse_args()
    try:
        print(install(bin_dir=args.bin_dir, refresh=not args.guidance))
        if args.guidance:
            print(install_guidance())
    except (RuntimeError, OSError, subprocess.CalledProcessError, ValueError) as error:
        print(f'install-checks: {error}', file=sys.stderr)
        raise SystemExit(1)
