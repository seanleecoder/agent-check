#!/bin/bash
# Executed through an installed wrapper naming the device's native Bash. The wrapper runs
# under the Python beside that Bash (Termux's own) when it is 3.11 or newer, not whatever
# python3 a project venv puts first on PATH. A desktop's system Python can predate 3.11, so
# then the first supported python3 or python3.N on PATH runs it. The check itself still gets
# the caller's PATH and environment. -I keeps a project's PYTHONPATH or sitecustomize
# from shadowing the wrapper's own imports; the check still inherits them.
CHECK_ROOT="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)" || exit 125
supported() {
  "$1" -I -c 'import sys; sys.exit(sys.version_info < (3, 11))' </dev/null >/dev/null 2>&1
}
candidates=("${BASH%/*}/python3" python3)
for ((minor = 40; minor >= 11; minor--)); do candidates+=("python3.$minor"); done
for python in "${candidates[@]}"; do
  if command -v "$python" >/dev/null 2>&1 && supported "$python"; then
    exec "$python" -B -I "$CHECK_ROOT/run-check.py" "$@"
  fi
done
echo 'agent-check: blocked (Python 3.11+ required; none beside Bash or on PATH)' >&2
exit 125
