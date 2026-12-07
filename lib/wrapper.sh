#!/bin/bash
# Git hooks and PATH commands are exec'd directly, and Android has no /bin/bash,
# so a committed `#!/bin/bash` script cannot run there. Install a two-line
# wrapper naming this device's bash instead; it runs the canonical script in
# place, so edits to it need no reinstall.
#
# The output must not change: install-checks.py recognises an installed command
# as its own by regenerating these exact bytes, and existing installs (including
# ones an earlier toolkit generated with a copy of this function) contain them.
install_bash_wrapper() {  # install_bash_wrapper <script> <installed-path>
  local bash_bin; bash_bin=$(command -v bash) || return 1
  # Writing over the script itself would leave a wrapper that execs itself.
  if [ "$1" -ef "$2" ]; then echo "refusing: $2 is $1" >&2; return 1; fi
  printf '#!%s\nexec %q %q "$@"\n' "$bash_bin" "$bash_bin" "$1" > "$2" && chmod 755 "$2"
}
