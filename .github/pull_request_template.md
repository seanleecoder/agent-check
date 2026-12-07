**What this changes and why**


**Checklist**

- [ ] A test that fails without this change.
- [ ] The offline suite passes: `python3 -B run-check.py --blocked-exit 125 -- python3 -B check-unittest.py tests --jobs 4`
- [ ] CHANGELOG.md updated if the command line or the README's Library table changed.
- [ ] Changes to the Termux runtime repair: ran on a Termux device (say which).
