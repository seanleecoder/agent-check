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
(`CHECK_CAPTURE=1`, see the README) needs the `claude` CLI and is not run in CI.

CI runs the offline suite on Ubuntu. The `macos` workflow runs it on macOS and is started by hand,
because GitHub often has no macOS runner free. Changes to the Termux runtime repair need a run on
a Termux device as well; say in the pull request where you ran it.

## Rules

- `lib/wrapper.sh` must keep generating byte-for-byte the wrappers that older installs contain;
  the installer recognises them that way. Do not change `install_bash_wrapper`'s output.
- The installer never replaces a command it did not generate.
- The `lib/` names listed in the README are a contract with other checkouts. Record every change to
  them, and to the command line, in [CHANGELOG.md](CHANGELOG.md) under the unreleased version.

## Releasing (maintainers)

1. Set `check_env.VERSION` and the newest CHANGELOG.md heading to the new version, with the date
   (a test keeps them equal); list breaking changes under **Breaking**.
2. Open a pull request; the CI matrix must pass on its final commit. Rerun it until it has passed
   three times in a row, to catch flaky tests.
3. Start the `macos` workflow on that commit, or run the offline suite on a Mac if it gets no runner.
   Run the suite on a Termux device, and the opt-in `CHECK_CAPTURE=1` live test.
4. Merge, then tag the merge commit `vX.Y.Z` (annotated) and push only that tag:
   `git push origin vX.Y.Z`. Never move a published tag.
5. Create the GitHub Release from the tag, with the CHANGELOG section as its notes.

Contributions are accepted under the [MIT license](LICENSE).
