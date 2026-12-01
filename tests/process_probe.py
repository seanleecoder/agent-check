"""Process state for the tests: /proc where Linux (and Android) provide it, else ps(1) (macOS).

Not a test module (discovery ignores it); tests and their generated fixtures import it by path.
"""
from pathlib import Path
import subprocess

PROC = Path('/proc/self/stat').exists()


def state(pid):
    """(state letter, parent pid, start time) for a live or zombie pid; None once it is gone."""
    if PROC:
        try:
            fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
        except (FileNotFoundError, ProcessLookupError):
            return None
        return fields[0], int(fields[1]), fields[19]
    # lstart is the start time to the second: with the pid it identifies the process.
    result = subprocess.run(['ps', '-o', 'stat=,ppid=,lstart=', '-p', str(pid)],
                            capture_output=True, text=True, env={'LC_ALL': 'C', 'PATH': '/bin:/usr/bin'})
    line = result.stdout.strip()
    if result.returncode or not line:
        return None
    letters, ppid, start = line.split(None, 2)
    return letters[0], int(ppid), start


def alive(pid):
    """Running or stopped; a zombie has already exited."""
    current = state(pid)
    return current is not None and current[0] not in ('Z', 'X')


def identity(pid):
    """A pid plus its start time, so a recycled pid is never mistaken for the original."""
    return [pid, state(pid)[2]]


def running(identity):
    pid, start = identity
    current = state(pid)
    return current is not None and current[2] == start and current[0] not in ('Z', 'X')


def parent(pid):
    return state(pid)[1]
