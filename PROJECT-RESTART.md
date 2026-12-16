# iPhone Wi-Fi Backup — project restart notes

**Last updated:** 16 December 2026  
**Current candidate:** 0.2.0-rc12  
**Status:** RC12 is published for independent review in PR #10. CI and fresh CodeRabbit/Qodo reviews are pending. Nothing is merged or installed.

## 1. Repository and review branches

- GitHub repository: https://github.com/travellingtrol-ship-it/iphone-wifi-backup
- RC4 review: https://github.com/travellingtrol-ship-it/iphone-wifi-backup/pull/1
- RC5 review: https://github.com/travellingtrol-ship-it/iphone-wifi-backup/pull/2
- RC6 review: https://github.com/travellingtrol-ship-it/iphone-wifi-backup/pull/3
- RC7 review: https://github.com/travellingtrol-ship-it/iphone-wifi-backup/pull/4
- RC8 review: https://github.com/travellingtrol-ship-it/iphone-wifi-backup/pull/5
- RC9 review: https://github.com/travellingtrol-ship-it/iphone-wifi-backup/pull/7
- RC6 branch: `fix/rc6-recovery-hardening`
- RC7 branch: `fix/rc7-persistent-recovery-identity`
- RC8 branch: `fix/rc8-marker-and-recovery-timestamps`
- RC9 branch: `fix/rc9-review-corrections`

The Codeberg repository was deleted. The Codeberg account is retained but dormant. GitHub is the active publication and review location.

RC6 is based on the RC5 review branch. PR #2 remains open as review history; PR #3 targets the RC5 branch. Do not merge either PR until independent review is complete and the user explicitly approves.

## 2. RC8 changes

- Existing generation UUID markers are directory-synced on every read before their identity is returned.
- Manual acceptance preserves the original transaction completion timestamp rather than resetting the scheduler interval.
- Recovery inspection reports whether a previous-generation rollback is actually available; messages no longer imply that a deleted previous generation remains usable.
- Two new regression tests cover marker-sync retry and delayed acceptance timestamp preservation; a third covers rollback availability reporting.

## 3. RC6 changes carried forward

RC6 addresses the eight distinct findings from the RC5 CodeRabbit review:

1. Persists a unique transaction ID and the staged generation's filesystem identity so a restored old generation is not counted as a completed full refresh.
2. Requires the recovery ID displayed by inspection when resolving a hold, preventing delayed commands from resolving a different transaction.
3. Records operator acceptance of a verified installed full generation in scheduler state. Restoring the previous generation does not advance the schedule.
4. Preserves an invalid installed candidate under a transaction-specific rejected name while restoring the previous generation.
5. Synchronises the backup-root directory after generation renames and deletions before advancing or clearing the journal.
6. Keeps dry-run read-only when a transaction journal or recovery candidate exists.
7. Verifies that the configured SSD mount is present and the backup root is on the mounted filesystem before recovery operations.
8. Returns exit status 75 when an explicit recovery command is skipped because the lock is held; ordinary timer lock skips remain successful.

The recovery journal records both staged and previous generation identities. A completed full swap remains journalled until scheduler state durably records its completion. A later normal invocation can clear an already-acknowledged journal without moving the schedule backwards.

## 3. RC7 changes

1. Replaces `st_dev`/`st_ino` generation identity with a persistent UUID marker inside each generation directory. Marker creation is file-synced and directory-synced.
2. Verification failure in `installed_pending_state` creates a manual recovery hold while preserving both generations and journal identities.
3. Recovery retries the backup-root directory sync before acknowledging completion, even when cleanup paths are already absent.
4. The recovered-install path syncs the backup root after the installation rename and before advancing the journal.
5. The full-command test isolates `STATE_DIR` inside its temporary directory.
6. RC7 reads RC5 schema-1 and RC6 schema-2 journals for inspection but refuses automatic recovery or resolution using legacy identities. A global preflight blocks every RC7 backup run, including dry runs, until all legacy journals are resolved with their matching older release. Do not downgrade while any schema-3 RC7 journal exists.

## 4. Recovery CLI

Inspect a hold:

```bash
"$IPHONE_BACKUP_PYTHON" "$HOME/bin/iphone-backup.py" --show-full-recovery A
```

The JSON output includes a transaction-specific `recovery_id`. Supply that exact value when resolving:

```bash
"$IPHONE_BACKUP_PYTHON" "$HOME/bin/iphone-backup.py" \
  --resolve-full-recovery A --resolution restore_previous \
  --recovery-id "<recovery_id>"
```

Supported resolutions are `restore_previous`, `accept_staging`, and `accept_installed`. If an invalid target is present, `restore_previous` moves it to a rejected-candidate directory and preserves it before restoring the previous generation.

## 5. Validation status and limits

The RC6 regression suite covers transaction identity, rollback detection, stale resolution IDs, failed staging acceptance, scheduler reconciliation, directory synchronisation, dry-run preservation, mounted-store checks and lock contention.

RC7 CI passed Python compilation and 73 automated tests on Python 3.12, commit `0953a6632a3d10a679fdafbb868879e525ae8186`; run: https://github.com/travellingtrol-ship-it/iphone-wifi-backup/actions/runs/49562021397.

GitHub Actions passed 65 tests on Python 3.12 for RC6 code revision `b80183f153610c02b84cbbfc8e8742fbc689b221`; Python syntax compilation also passed. Subsequent commits update documentation only. CI run: https://github.com/travellingtrol-ship-it/iphone-wifi-backup/actions/runs/49548248208

The tests use temporary directories and mocks. They do not prove physical SSD power-loss durability, real iPhone backup/restore, Wi-Fi interruption/resume, GNOME Keyring availability under systemd, or unattended operation.

The verifier decrypts and enumerates the backup manifest; it does not decrypt/checksum every payload file. Incremental backups update the selected generation in place, so an interrupted incremental transfer may leave that generation partially updated while the alternate generation remains untouched.

Email/iPhone storage alerts, the >10-day full-backup alert, the dated settings-change log, and a tested restore workflow remain unimplemented.

## 6. Agreed operating requirements

- Maintain two encrypted local generations, Backup-A and Backup-B, on the external SSD.
- Ordinary backups are incremental and scheduled every five days after the last successful verified backup.
- Full A refreshes occur quarterly; full B follows five days after A.
- Below 50 GiB free, postpone or stop the backup. From 50–100 GiB, proceed with a warning.
- If the iPhone is unavailable, retry on a later timer tick; the five-day interval starts after successful verification.
- Do not use iCloud.
- Do not install or enable automation until peer review is complete and the user explicitly approves.

## 7. Project operating rules

- Keep secrets, identifiers, private environment files, backup data and personal local paths out of public commits.
- Do not invent or configure Git identity.
- Do not alter the user's real backups or run a real restore during source review.
- Distinguish CI simulations from physical-device tests.
- Do not claim payload-level integrity, unattended operation or restore capability until directly tested.
- Preserve the user's one-action-at-a-time workflow when giving local terminal instructions.

## 8. Main project files

- `iphone-backup.py` — scheduler, storage policy, backup runner, verification and transaction recovery.
- `test_iphone_backup.py` — unit and simulation tests.
- `iphone-backup.service`, `iphone-backup.timer` — systemd user units.
- `iphone-backup-launcher.sh` — environment/virtualenv launcher.
- `backup.env.example` — placeholders for private local configuration.
- `README.md`, `REVIEW-REPORT.md`, `TEST-RESULTS.txt` — project documentation and validation record.
- `.github/workflows/tests.yml` — Python compilation and unit-test workflow.


## RC9 changes (15 December 2026)

- Corrects the RC8 CI failure by separating marker validation from directory fsync; transient fsync errors retain their real exception and do not mark a valid UUID corrupt.
- Validates generation-marker JSON shape and makes recovery inspection resilient to malformed marker data.
- Computes rollback availability using the same previous/staging identity conditions enforced by the restore resolver.
- Requires accept_staging to match the journal's staged-generation UUID before accepting it; preserves transaction metadata on post-rename verification failure.
- Loads timezone and initial baseline configuration at runtime, avoiding import-time timezone failure and stale environment capture.
- Adds regression tests for marker sync retry, malformed marker handling, rollback eligibility, staged-generation replacement, and runtime baseline configuration.

RC9 is an open peer-review candidate. CI passed syntax compilation and 81 automated tests on Python 3.12 (tested code commit 8ec4f0174e8f02ae7b73bbeb812fe4cd2aa22b65; run 49641906748). Independent CodeRabbit and Qodo reviews have been requested and are pending. The verification and dependency checks performed locally apply to the existing ~/iphone-verify-env only; they do not prove the future production service environment.

Known design limits remain unchanged: incremental backups write directly into the active generation, so interruption can partially update that slot; the verifier checks the encrypted manifest but does not independently audit every payload file. Physical-device, SSD power-loss, unattended service and restore tests remain outstanding.


RC9 CI result: Python syntax compilation PASSED; 81 automated tests PASSED on GitHub Actions / Ubuntu 26.04.1 / Python 3.12. Run: https://github.com/travellingtrol-ship-it/iphone-wifi-backup/actions/runs/49641906748. This validates only mocked/unit/simulation tests, not the physical iPhone, SSD, keyring, restore or unattended systemd behaviour.


## RC12 review findings and changes

RC11 received completed CodeRabbit and Qodo reviews on commit 92a075cc3a237a0f5668e21a4eb63cde2356e15a. Their actionable findings included dry-run mode dispatch, ambiguous installed-candidate acceptance, identity-blind cleanup, timestamp parsing dependent on configured timezone, incomplete rollback retry handling, pre-install interrupted-swap recovery, state-save ordering before previous-generation retirement, stale version/documentation labels, and broad CI token permissions/duplicate triggers. RC12 contains targeted corrections for these findings. Its automated validation and independent reviews must be assessed separately; no physical-device, SSD, restore or unattended-service testing is implied.
