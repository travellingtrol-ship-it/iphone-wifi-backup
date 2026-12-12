# Contributing

This repository is seeking independent technical review of the backup runner, scheduling, recovery logic, storage safeguards, tests and Linux service integration.

Before opening an issue or proposing a change:

- Run the full unittest suite and Python syntax compilation.
- Include the exact software version and a minimal reproducible test case.
- Explain whether a change affects full-backup replacement, incremental behavior, state transitions or recovery.
- Add regression tests for changed behavior.
- Keep real device identifiers, local mount paths, IP addresses, backup contents, keyring values and personal logs out of public reports.

Contributions to this project are licensed under GPL-3.0-or-later. By submitting a contribution, you agree that it may be distributed under that license. Please include the SPDX identifier in new source files.
