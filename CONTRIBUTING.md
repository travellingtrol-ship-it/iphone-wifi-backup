# Contributing

This repository is seeking independent technical review of the backup runner, scheduling, recovery logic, storage safeguards, tests and Linux service integration.

Before opening an issue or proposing a change:

- Run the full unittest suite and Python syntax compilation.
- Include the exact software version and a minimal reproducible test case.
- Explain whether a change affects full-backup replacement, incremental behavior, state transitions or recovery.
- Add regression tests for changed behavior.
- Keep real device identifiers, local mount paths, IP addresses, backup contents, keyring values and personal logs out of public reports.
- Identify third-party code, copied text, generated material and applicable licences.

By submitting a contribution, you confirm that you have the rights needed to submit it and that, to the extent you control copyright in it, you license it under GPL-3.0-or-later. You retain your copyright; no assignment of ownership is requested. See [`LICENSING.md`](LICENSING.md) for the project's authorship and licensing approach.
