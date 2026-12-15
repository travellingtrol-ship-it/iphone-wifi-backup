# Technical review report — 0.2.0-rc6

Updated: 15 December 2026

## Technical review baseline

The RC6 candidate was tested by GitHub Actions on Ubuntu 26.04.1 with Python 3.12:
- Python syntax compilation passed for `iphone-backup.py` and `test_iphone_backup.py`.
- 65 automated unit tests passed.
- CI run: https://github.com/travellingtrol-ship-it/iphone-wifi-backup/actions/runs/49548248208
- The workflow used temporary directories and mocks. It did not use a physical iPhone, the GNOME Keyring, or the backup SSD.

The RC5 CodeRabbit review was a static/finite-model review. Its report explicitly stated that repository code was not executed for the cited interruption sequence. RC6 adds regression tests for those reported states.

## Changes in RC6

1. **Generation identity and rollback detection:** the journal persists a unique transaction ID, the staged generation's device/inode identity, and the previous generation's identity. A restored previous generation is distinguished from the newly installed generation and is not credited as a full refresh.
2. **Stale resolution protection:** inspection displays the transaction ID, and the CLI requires that exact ID for a resolution. The active journal is checked while holding the exclusive lock.
3. **Scheduler acknowledgement:** a verified full generation remains in an `installed_pending_state` journal phase until scheduler state records its completion. Operator acceptance of an installed full generation updates the schedule; restoring the previous generation does not.
4. **Invalid-target fallback:** `restore_previous` can move an invalid target to a transaction-specific rejected-candidate directory, preserve it, and restore the previous generation. A previously completed rollback can also be acknowledged without counting it as a full refresh.
5. **SSD directory durability:** generation renames and deletions are followed by `fsync(BACKUP_ROOT)` before advancing the journal or clearing the hold. This applies to installation, rollback, automatic recovery and explicit resolution.
6. **Read-only dry run:** a pending journal is included in the recovery guard. Dry-run does not consume journal evidence or alter generation directories.
7. **Mounted-store check:** recovery CLI commands and scheduled recovery verify that the configured SSD mount is mounted and the backup root resides on that filesystem. Storage checks enforce the same-filesystem condition.
8. **Lock contention status:** inspection/resolution return exit status 75 when skipped because the lock is held. Ordinary timer invocations retain the existing successful skip status.

## Remaining technical limitations

- The verifier checks required metadata, encryption status, password access and the decrypted manifest. It does **not** independently decrypt or checksum every payload file.
- Incremental backups modify the selected generation in place. If a transfer is interrupted, that generation may be partially updated; the alternate A/B generation is left untouched. Physical-device testing of this failure mode remains outstanding.
- The end-to-end A/B test uses a simulated device CLI and mocks the verifier. The unmocked verification path has unit tests with mocked Secret Service and pyiosbackup components, not a real encrypted device backup.
- Physical SSD power-loss durability has not been tested. CI verifies that the code calls the directory-sync routine in simulated rename flows; it cannot prove the SSD/controller/cache behavior.
- The timer, Wi-Fi discovery, keyring availability under the user's systemd session, retry behaviour and restore have not been validated on the physical laptop/iPhone combination.
- A real restore has not been tested.
- Email/iPhone notifications, the >10-day full-backup warning and the dated settings/configuration-change log are not implemented.

## Review conclusion

RC6 implements changes for all eight distinct findings in the RC5 CodeRabbit review, including the additional scenarios described in the four inline comments. The automated test suite and syntax compilation pass. This remains a draft peer-review candidate, not production-ready or approved for unattended backups. Obtain another independent review and complete physical-device validation before considering installation.
