# Technical review report — 0.2.0-rc4

Updated: 12 December 2026

## Technical review baseline

The 0.2.0-rc4 candidate was tested by GitHub Actions on Ubuntu 26.04.1 with Python 3.12:
- Python syntax compilation passed for `iphone-backup.py` and `test_iphone_backup.py`.
- 47 automated unit tests passed.
- The CI run exercised the Python unit suite and compilation only; it did not use a physical iPhone, the GNOME Keyring, or the backup SSD.

CI run: https://github.com/travellingtrol-ship-it/iphone-wifi-backup/actions/runs/49020980779

## Changes in rc4

1. **Safe handling of ambiguous verification failures:** `recover_full_transaction()` no longer treats every verification exception as proof of corruption. If the installed candidate cannot be verified while the previous generation still exists, it preserves both directories, logs a critical error and stops for manual resolution.
2. **Safer full-swap rollback:** if installing the staged generation fails, the runner attempts to restore the previous generation. If that rollback also fails, it logs a critical error and explicitly preserves the previous and staging paths for manual recovery.
3. **Dynamic keyring lookup:** the Secret Service command is now built at verification time from the current configured tool, service name and UDID, rather than frozen at module import.
4. **Slot validation:** transaction path construction rejects slot values other than A or B.
5. **Expanded regression tests:** tests cover verification exceptions preserving both generations, successful rollback after a failed stage rename, failed rollback preserving the previous directory, dynamic keyring command construction, and a real non-dry-run invocation in the 50–100 GiB warning band.
6. Added a GitHub Actions workflow to compile the Python files and run the test suite on pushes and pull requests.

## Remaining technical limitations

- The verifier checks required metadata, encryption status, password access and the decrypted manifest. It does **not** independently decrypt or checksum every payload file.
- Incremental backups modify the selected generation in place. If a transfer is interrupted, that generation may be partially updated; the alternate A/B generation is left untouched. Physical-device testing of this failure mode remains outstanding.
- The end-to-end A/B test uses a simulated device CLI and mocks the verifier. The unmocked verification path has unit tests with mocked Secret Service and pyiosbackup components, not a real encrypted device backup.
- The timer, Wi-Fi discovery, keyring availability under the user's systemd session, retry behaviour and restore have not been validated on the physical ThinkPad/iPhone combination.
- A real restore has not been tested.
- Email/iPhone notifications and the dated settings/configuration-change log are not implemented.

## Review conclusion

The rc4 changes address the destructive recovery behaviour identified by the Gemini and source-code reviews. Automated tests pass. The candidate is improved but remains a peer-review build, not production-ready or approved for unattended backups. Continue independent review and physical-device validation before installation.
