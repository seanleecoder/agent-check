# Contributing

Issues and pull requests are welcome. Keep changes small and include a test that fails without
them.

## Run the tests

```bash
python3 -B run-check.py --blocked-exit 125 -- python3 -B check-unittest.py tests --jobs 4
```

The suite needs only Python 3.11+ and Bash. An empty collection is a failure, not a pass. Keep
temporary fixtures in a short system `$TMPDIR` outside any Git checkout: deep paths exceed Unix
socket limits, and a checkout above them changes Git discovery. The opt-in live test
(`CHECK_CAPTURE=1`, see the README) needs the `claude` and `codex` CLIs and is not run in CI.

CI runs the offline suite on Ubuntu and macOS. Changes to the Termux runtime repair need a run on
a Termux device as well; say in the pull request where you ran it.

## Rules

- `lib/wrapper.sh` must keep generating byte-for-byte the wrappers that older installs contain;
  the installer recognises them that way. Do not change `install_bash_wrapper`'s output.
- The installer never replaces a command it did not generate.
- The `lib/` names listed in the README are a contract with other checkouts; call out changes to
  them in the release notes.

Contributions are accepted under the [MIT license](LICENSE).
