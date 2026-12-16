# Technical review report — 0.2.0-rc11

Updated: 15 December 2026

## Technical review baseline

The RC6 baseline was tested by GitHub Actions on Ubuntu 26.04.1 with Python 3.12:
- Python syntax compilation passed for `iphone-backup.py` and `test_iphone_backup.py`.
- 65 automated unit tests passed.
- CI run: https://github.com/travellingtrol-ship-it/iphone-wifi-backup/actions/runs/49548248208
- The workflow used temporary directories and mocks. It did not use a physical iPhone, the GNOME Keyring, or the backup SSD.

The RC5 CodeRabbit review was a static/finite-model review. Its report explicitly stated that repository code was not executed for the cited interruption sequence. RC6 adds regression tests for those reported states.

## Changes carried forward from RC6

1. **Generation identity and rollback detection:** the journal persists a unique transaction ID, the staged generation's device/inode identity, and the previous generation's identity. A restored previous generation is distinguished from the newly installed generation and is not credited as a full refresh.
2. **Stale resolution protection:** inspection displays the transaction ID, and the CLI requires that exact ID for a resolution. The active journal is checked while holding the exclusive lock.
3. **Scheduler acknowledgement:** a verified full generation remains in an `installed_pending_state` journal phase until scheduler state records its completion. Operator acceptance of an installed full generation updates the schedule; restoring the previous generation does not.
4. **Invalid-target fallback:** `restore_previous` can move an invalid target to a transaction-specific rejected-candidate directory, preserve it, and restore the previous generation. A previously completed rollback can also be acknowledged without counting it as a full refresh.
5. **SSD directory durability:** generation renames and deletions are followed by `fsync(BACKUP_ROOT)` before advancing the journal or clearing the hold. This applies to installation, rollback, automatic recovery and explicit resolution.
6. **Read-only dry run:** a pending journal is included in the recovery guard. Dry-run does not consume journal evidence or alter generation directories.
7. **Mounted-store check:** recovery CLI commands and scheduled recovery verify that the configured SSD mount is mounted and the backup root resides on that filesystem. Storage checks enforce the same-filesystem condition.
8. **Lock contention status:** inspection/resolution return exit status 75 when skipped because the lock is held. Ordinary timer invocations retain the existing successful skip status.

## RC7 changes addressing CodeRabbit's RC6 review

1. Generation identity is now a UUID marker stored and synced inside each generation directory; it does not depend on Linux device numbers or inode numbers.
2. Verification failure in `installed_pending_state` changes the journal to `manual_recovery_required`, preserving both candidate generations and their recorded identities.
3. Recovery retries `fsync(BACKUP_ROOT)` before returning a recovered completion, even when cleanup paths are already absent.
4. Recovery syncs the backup root after the installation rename and before writing `installed_pending_state`.
5. The full-command test redirects `STATE_DIR` into its temporary directory.
6. RC7 can inspect RC5 schema-1 and RC6 schema-2 journals but refuses to reinterpret them. A global preflight blocks all backup activity, including dry runs, until the matching older release resolves any legacy journal.

## RC7 validation baseline

The RC7 candidate was tested by GitHub Actions on Ubuntu 26.04.1 with Python 3.12:
- Python syntax compilation passed for `iphone-backup.py` and `test_iphone_backup.py`.
- 73 automated unit tests passed.
- CI run: https://github.com/travellingtrol-ship-it/iphone-wifi-backup/actions/runs/49562021397
- Tested source commit: `0953a6632a3d10a679fdafbb868879e525ae8186`.
- Tests use temporary directories and mocks; no physical iPhone, keyring or backup SSD was used.

## Remaining technical limitations

- The verifier checks required metadata, encryption status, password access and the decrypted manifest. It does **not** independently decrypt or checksum every payload file.
- Incremental backups modify the selected generation in place. If a transfer is interrupted, that generation may be partially updated; the alternate A/B generation is left untouched. Physical-device testing of this failure mode remains outstanding.
- The end-to-end A/B test uses a simulated device CLI and mocks the verifier. The unmocked verification path has unit tests with mocked Secret Service and pyiosbackup components, not a real encrypted device backup.
- Physical SSD power-loss durability has not been tested. CI verifies that the code calls the directory-sync routine in simulated rename flows; it cannot prove the SSD/controller/cache behavior.
- The timer, Wi-Fi discovery, keyring availability under the user's systemd session, retry behaviour and restore have not been validated on the physical laptop/iPhone combination.
- A real restore has not been tested.
- Email/iPhone notifications, the >10-day full-backup warning and the dated settings/configuration-change log are not implemented.

## Review conclusion

RC7 implements changes for the five findings in the RC6 CodeRabbit review. Its syntax compilation and 70 automated tests pass in GitHub Actions. This remains a draft peer-review candidate, not production-ready or approved for unattended backups. Obtain independent review and complete physical-device validation before considering installation.


## RC7 CodeRabbit review and RC8 responses

The RC7 CodeRabbit review raised two Minor findings and one Trivial finding:

1. **Generation-marker durability:** an existing marker could be returned after a prior directory fsync failure without retrying the sync. RC8 now syncs the generation directory on every existing-marker read before returning its UUID. A regression test simulates the failed sync and verifies that the retry repeats it without changing the UUID.
2. **Completion timestamp:** accepting an installed generation after a delayed manual hold could replace the original completion timestamp with the later acceptance time. RC8 preserves the journal's original `completed_at` for both installed and staged acceptance. A regression test accepts a generation three days later and checks scheduler state against the original timestamp.
3. **Rollback availability:** a verification hold could imply that a previous generation remained available after it had already been deleted. RC8 reports `rollback_available` based on an existing previous generation or a provably restored previous generation, and recovery errors now refer to existing candidates rather than promising a rollback copy.

RC8 is a draft review branch. Its CI result is pending; no installation or merge has occurred.


## RC9 responses to independent source reviews

RC9 addresses the RC8 CI failure and the material RC8 review findings:

1. Marker JSON parsing/UUID validation is isolated from directory fsync. A valid marker whose fsync fails now raises the original filesystem error; the marker remains unchanged and retry repeats the sync.
2. Recovery inspection validates generation-marker JSON shape and remains usable when a marker is malformed. It does not claim rollback is available merely because a path exists.
3. A shared rollback-eligibility check validates the recorded previous-generation UUID and any staged candidate against the journal. The restore resolver applies the same identity checks before moving or deleting candidates.
4. accept_staging requires the staging generation UUID to match the inspected journal before verification or rename, preventing stale timestamps from being applied to a replacement directory.
5. The timezone is loaded after application logging setup, avoiding import-time failure before logging is configured.
6. Initial baseline values are read when initial_state() is called, not captured at module import.

The accept_staging error path explicitly carries forward the previous identity and original completion timestamp. The previously reported concern that write_transaction_journal silently lost those fields was not reproduced: the helper inherited omitted values from the current journal. RC9 still passes them explicitly for clarity.

The two architectural limitations remain: incremental backups modify their active generation in place, and verification enumerates the decrypted manifest without auditing every payload. CI uses synthetic directories and mocks; no physical SSD, iPhone, restore or power-loss behaviour is established by these tests.


## RC10 review corrections (2026-12-15)

- Recovery inspection now reads generation markers without creating them; missing/malformed markers make eligibility unavailable, while filesystem I/O errors remain distinguishable and propagate.
- Rollback availability is limited to schema-3 manual-recovery holds and requires the same previous/staging layout the resolver can act on; an already-restored target is considered only when the previous path is absent.
- Recovery validates the configured timezone before any mutating resolution, preventing accept-staging from renaming a candidate before timestamp creation fails.
- Regression tests cover read-only inspection, manual-hold/layout eligibility, and invalid-timezone preflight.

RC10 is a review candidate only. CI and independent review status are tracked in its pull request. Existing limitations remain: incremental backups modify the selected generation in place; verification does not audit every payload; physical-device, unattended, interruption/resume, and restore tests remain outstanding.


## RC11 corrections from independent RC10 reviews (2026-12-16)

RC10 was not a passing candidate. Its Python syntax compilation passed, but the GitHub Actions unit-test job failed (run 49656011142). Qodo and CodeRabbit independently identified a displaced `verify_backup` patch decorator in `test_iphone_backup.py`; the decorator had been attached to the new inspection test instead of the verification-failure test. RC11 moves it back to the intended test.

Additional RC10 review corrections:

1. The invalid-timezone regression test now expects `ZoneInfoNotFoundError`, mocks verification to succeed if reached, and asserts verification is not called before timezone validation. This prevents an unrelated verification error from satisfying the test.
2. Recovery inspection now preserves and emits the transaction/recovery ID if reading the installed target's marker raises an I/O error. The affected `previous_already_restored` check is reported as indeterminate (`null`) with a diagnostic; independent rollback eligibility can still be evaluated against the recorded previous generation. If the previous/staging identity check itself encounters an I/O error, rollback eligibility is reported as indeterminate rather than aborting the inspection output.
3. Timezone validation is now limited to acceptance operations that actually need to create a new completion timestamp, and that timestamp is computed before verification or filesystem mutation. `restore_previous` remains timezone-independent.
4. The test-results record distinguishes the failed RC10 CI run from the earlier RC9 81-test baseline. RC11 results are recorded only after CI completes.

RC11 validation status is pending its own GitHub Actions run. Tests use synthetic directories and mocks; no physical iPhone, backup SSD, power-loss, unattended service, interrupted Wi-Fi transfer, or restore test is performed by CI.


## RC11 automated validation result

On 16 December 2026, GitHub Actions completed Python syntax compilation and all 85 automated unit tests successfully on commit `893c3931974daf6c44cb2ffcba28392e9ebc0cc6` (run 49734215894, Ubuntu 26.04.1, Python 3.12). The workflow uses temporary directories and mocks only. It does not validate physical iPhone, keyring, SSD power-loss, unattended service, interrupted Wi-Fi transfer, or restore behaviour. The report's RC11 review corrections above remain subject to fresh independent review.


## RC12 responses to independent RC11 reviews (2026-12-16)

CodeRabbit completed a review of RC11 commit 92a075cc3a237a0f5668e21a4eb63cde2356e15a and reported major dry-run dispatch and recovery/durability risks, plus rollback-candidate eligibility and documentation issues. Qodo completed a seven-finding review of the same head, including test assertion mismatch, ambiguous acceptance without a staged identity, deletion of replaced generations, timezone-dependent journal parsing, pre-install interrupted-swap recovery, inconsistent release records, and CI permissions/triggers.

RC12 changes include: rejecting conflicting recovery CLI modes; requiring the journal's staged identity for accept_installed; preserving the previous generation until scheduler state is saved; validating identities before recovery cleanup; validating stored ISO timestamps using their embedded offsets without loading the configured timezone; retrying rollback cleanup sync when staging has already disappeared; recovering an identity-matched previous/staging layout after a pre-install interruption; correcting the two recovery assertion patterns; setting the version to 0.2.0-rc12; and restricting workflow token permissions and push triggers.

These are source changes only. RC12 CI has not yet been confirmed, and fresh independent reviews are pending. No physical iPhone, keyring, backup SSD, power-loss, restore, Wi-Fi interruption/resume, or unattended systemd test has been performed.


## RC12 automated validation result (2026-12-16)

The first RC12 workflow run (49745668532) passed Python compilation but exposed one failing acceptance fixture: it did not provide the now-required recorded staged/previous generation identities. The fixture was corrected. The subsequent GitHub Actions run 49745733114 passed Python 3.12 syntax compilation and all 85 automated unit tests on commit 063f19577f3cfb39119987259ddcd27e03f77b0d (Ubuntu runner). The tests use temporary directories and mocks only. Fresh CodeRabbit and Qodo reviews of RC12 remain pending; this CI result is not physical-device, SSD power-loss, restore, Wi-Fi interruption/resume, keyring-under-systemd or unattended-service validation.
