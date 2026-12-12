# Independent code review — 0.2.0-rc2

Reviewed: 12 December 2026

## Files reviewed
- `iphone-backup.py`
- `test_iphone_backup.py`
- `systemd/iphone-backup.service`
- `systemd/iphone-backup.timer`
- Public configuration and contributor documentation

## Changes made from the uploaded candidate

9. Applied the project-owner licensing decision: GPL-3.0-or-later; added the complete `LICENSE`, SPDX notices and contribution terms.

1. Replaced the user-specific Python shebang with `/usr/bin/env python3`.
2. Removed the personal mount path, device UDID, virtual-environment path, and fixed backup history from the public runner. Deployment-specific values now come from a private systemd environment file.
3. Added optional explicit mobdev2 host configuration; Bonjour discovery remains the default.
4. Made the 50 GiB threshold unconditional in the monitoring function. Every backup invocation stops below the agreed reserve; there is no bypass flag.
5. Start the backup CLI in its own process group and terminate the group on timeout, low disk space, unmounted storage, or interruption.
6. Validate that stored full-backup timestamps do not lie after `last_success`.
7. Hardened `--initialize`: it checks the mount and storage layout and verifies the existing Backup-B before writing initial state; it refuses to overwrite existing state.
8. Added `--version` and public documentation/templates.

## Test results

- 44 automated tests passed.
- Python syntax compilation passed.
- Tests run in an isolated environment with simulated CLI and filesystem operations.

## Upstream cross-check

- The `pymobiledevice3 backup2 backup` documentation confirms that the backup is written under a per-device UDID directory, defaults to incremental when valid metadata exists, and supports `--full`, `--mobdev2`, and `--mobdev2-host`. Its documented behavior also forces a full backup for empty or incomplete backup directories.
- The `pyiosbackup` package documentation shows the same `Backup.from_path(path, password)` and `iter_files()` API used by this verifier.
- systemd timer documentation describes `Persistent=true` for catching up missed calendar timer activations.

## Limitations

- The verifier decrypts and enumerates the manifest; it does not independently decrypt every payload.
- The timer calendar expression was parsed successfully with `systemd-analyze calendar`. Unit syntax was checked with a placeholder executable; actual `%h` paths and user-session behavior have not been validated on the target ThinkPad.
- Wi-Fi discovery, keyring availability under systemd, retry behavior, and restore remain to be tested on the physical iPhone.
- Email/iPhone notifications and the dated settings-change log remain planned features, not implemented functionality.
- Project license selected: GPL-3.0-or-later; full text included as `LICENSE`.

## Review conclusion

The A/B backup core is substantially hardened and its simulated test suite passes. It is suitable for public technical review as a release candidate, not yet for an unconditional production-readiness claim.
