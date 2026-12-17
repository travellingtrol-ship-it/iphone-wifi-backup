# Clean Rebuild — Implementation Plan v1

Status: implementation baseline; not a release or installation candidate.
Branch: implementation/clean-rebuild-v1
Architecture source: BACKUP-TRANSACTION-DESIGN.md (reviewed design branch, commit 2dbddc2db9e4eb95b6b4b329505580e2a9070f22).

## 1. Decision

Replace the existing runner with a new implementation. Do not incrementally refactor the old 0.2.0-rc3 runner or promote the in-memory transaction model into production code. Preserve the old code, tests, review reports and RFC as historical evidence and requirements references.

The new implementation is a small Python package with explicit interfaces and a real filesystem transaction engine. It will be built in this order: domain model and state schema; filesystem primitives; transaction/recovery engine; backup-tool adapter; verifier; scheduler/policy; notifications and service integration.

## 2. User contract

- Local encrypted backups only; no cloud backup dependency.
- Target device is identified by configured UDID; discovery supports Bonjour and an optional fixed mobdev2 host.
- Two independent generations, Backup-A and Backup-B, on the configured external SSD.
- Normal incremental backup opportunity every five days. The next interval starts only after successful backup and verification.
- Full refresh every three months, staggered: A then B five days later.
- The next A full refresh replaces the original USB-created A generation with a fresh Wi-Fi full backup.
- Preserve at least one independently recoverable known-good generation throughout candidate creation and pre-commit recovery.
- Below 50 GiB free, stop/postpone safely. At 50–100 GiB, proceed with a once-daily warning. At or above 100 GiB, no storage warning.
- One shared once-daily throttle for email and iPhone alerts below 100 GiB.
- Warn once daily if more than ten days pass without a successful full backup.
- Requirement interaction to confirm before installation: full refreshes are scheduled quarterly, while the full-age warning threshold is ten days. Under that literal policy, the warning remains due for most of each quarter (subject to the once-daily throttle); this implementation preserves the stated threshold rather than silently changing it.
- Detect the device when available and retry a pending backup opportunity; a failed/unavailable run never advances schedule credit.
- Maintain dated run, verification and identifiable settings-change records. Do not imply that iOS exposes a universal settings-change history.
- Provide an encrypted-backup restore workflow, but claim restore-tested only after a physical restore and post-restore checks.
- No iCloud.

## 3. Package boundaries

Planned source layout:

- `src/iphone_backup/config.py` — strict configuration parsing, validation and redaction.
- `src/iphone_backup/models.py` — typed generation, verification, transaction and scheduler records.
- `src/iphone_backup/state_store.py` — versioned internal state; atomic write, fsync, schema validation and migration refusal.
- `src/iphone_backup/locking.py` — one process-wide exclusive lock for run, inspect, recover and maintenance.
- `src/iphone_backup/storage.py` — mount/filesystem identity checks, capacity monitoring, safe paths and filesystem durability primitives.
- `src/iphone_backup/generation.py` — generation markers, UUID identity, metadata and verification evidence.
- `src/iphone_backup/transaction.py` — production filesystem transaction state machine, commit, rollback, retirement and recovery.
- `src/iphone_backup/backup_tool.py` — narrow adapter for pymobiledevice3; no shell interpolation; controlled process-group shutdown.
- `src/iphone_backup/verification.py` — keyring lookup and encrypted manifest verification; explicit assurance level.
- `src/iphone_backup/scheduler.py` — five-day cadence and quarterly staggered full refresh.
- `src/iphone_backup/monitor.py` — in-transfer free-space monitoring and safe stop.
- `src/iphone_backup/notifications.py` — once-daily shared alert throttle and email/iPhone delivery adapters.
- `src/iphone_backup/settings_audit.py` — dated comparison of supported backup artifacts, with explicit coverage limitations.
- `src/iphone_backup/cli.py` — run, dry-run, inspect, recover and verify commands.
- `tests/` — unit tests, real temporary-filesystem tests, fault-injection tests and adapter contract tests.

The installed entry point will be a small launcher. Configuration, state, logs and credentials remain outside the source tree. The backup password is obtained from Secret Service and never printed, logged or passed in process arguments.

## 4. Core safety model

### 4.1 Persistence domains

Internal state and external SSD are separate persistence domains. One versioned internal state record contains both scheduler progress and transaction phase. It is written using temp-file + flush + fsync + atomic replace + parent-directory fsync. External paths are reconciled from transaction IDs and generation UUIDs, never timestamps or directory names alone.

### 4.2 Generation identity and verification

Every generation has a random UUID marker and records device identity, backup format/tool versions, creation/update times, full/incremental lineage and verification evidence. A UUID is identity evidence, not proof that payload data is intact.

Verification reports distinct levels: metadata; encrypted manifest; payload audit; physical restore tested. The initial automated gate requires encrypted manifest verification and a complete filesystem inventory. It must not label this as a payload audit or restore test.

### 4.3 Full backups

Build a new full backup in a unique staging directory on the same mounted filesystem as the target slot. Monitor free space throughout. After the writer closes, inventory paths and file types, fsync regular files and directories bottom-up, request syncfs on the target filesystem, revalidate generation identity and verification, then execute the reviewed transaction protocol. Fail closed if the selected filesystem cannot support the required operations.

### 4.4 Incremental backups — explicit safety decision

Never run an incremental backup directly against the only active generation.

Create a separate working copy of the active generation and run the incremental writer against that copy. Prefer a filesystem-supported reflink clone only after capability detection and tests establish that the copy is independent under the writer's actual file-replacement and in-place-write behaviour. Hardlinks are prohibited. If reflink independence cannot be established, use a complete ordinary copy when space permits; otherwise postpone the incremental run and preserve the active generation. Do not silently downgrade safety or claim interruption-safe resume.

The candidate is promoted only after verification and the same durability/transaction gates as a full candidate. The former active generation remains available as rollback until COMMITTED.

### 4.5 Transaction phases

Use the reviewed RFC's explicit phases: PREPARING, CANDIDATE_READY, SWAP_INTENT, OLD_PARKED, NEW_INSTALLED, INSTALLED_VERIFIED, COMMITTED, RETIRE_INTENT, RETIRING and DONE. Rollback has durable intent/progress phases. Every namespace mutation has an identity check, a durable intent, rename on the same filesystem, parent-directory fsync and restart rule.

Before COMMITTED, previous remains intact and rollback eligible. After COMMITTED, scheduler credit stands; retirement is retryable garbage collection only. Quarantine is never rollback eligible. Any ambiguity preserves all extant paths and enters NEEDS_OPERATOR without destructive guessing.

### 4.6 Storage and subprocess interruption

Check free space before work and continuously during transfer/copy. Below 50 GiB, request controlled process shutdown and wait for a defined, configurable grace period (initial default: 30 seconds). If the writer has not exited when the grace period expires, send SIGTERM to its process group and wait a second bounded interval (initial default: 10 seconds); if it still has not exited, send SIGKILL to the process group and wait for confirmed process exit/reaping. The implementation must bound every wait, handle already-exited processes, and record the actual exit status. Only after the writer has exited and been reaped may the candidate be marked incomplete and cleanup/recovery begin. Never promote it. Preserve active and rollback generations. Record the event and apply the shared daily alert throttle.

## 5. Implementation and verification sequence

1. Implement typed models, strict config and atomic state store.
2. Implement filesystem/mount primitives and generation identity.
3. Implement the real transaction engine directly against temporary directories.
4. Add crash-cut and fault-injection tests at every durable state write, rename, fsync and retirement deletion boundary.
5. Add the backup-tool adapter and verification adapter.
6. Implement safe incremental working-copy selection; tests must prove clone independence or require ordinary copy.
7. Integrate scheduler, capacity monitor, logging and notifications.
8. Add CLI inspection/recovery and systemd templates.
9. Run full automated suite and static/security checks; inspect exact tested commit.
10. Request CodeRabbit and Qodo review of the exact implementation commit; resolve material findings. Request Gemini/Claude reviews if authenticated access is available.
11. Deliver standalone script/package, configuration template, installation guide, recovery/restore guide, test report and handover from the exact reviewed commit.

## 6. Mandatory tests

- Every transaction crash cut: before/after each state write, rename, fsync, verification and deletion.
- Process termination and restart using persisted JSON and actual temporary filesystem paths.
- ENOSPC, EIO, read-only remount, missing mount, wrong filesystem UUID, replaced directory, symlink/path escape, duplicate/mismatched generation UUIDs and stale staging.
- Failure during recursive quarantine deletion; prove it is resumable and never rollback eligible.
- Internal state corruption/newer schema; prove no SSD mutation.
- Concurrent invocations; prove one lock serializes all mutations.
- Free-space threshold crossed during both full and incremental work.
- Incremental working-copy independence under simulated writer replacement and in-place mutation.
- Backup tool unavailable/device absent; prove schedule credit does not advance.
- Keyring unavailable; prove no password leakage and no mutation.
- Verification failure; prove candidate is never promoted.
- Dry-run; prove zero mutations.
- Test evidence distinguishes mocks, temporary filesystem tests and physical-device tests.

## 7. Physical-device gates before unattended use

- Encrypted Wi-Fi full backup to staging and offline verification.
- Incremental run against an independent working copy; prove old generation remains intact.
- Disconnect/reconnect SSD at controlled safe points.
- Interrupt a transfer and establish whether the backup tool can safely resume; otherwise always restart in a fresh candidate.
- Reboot/unlock session and test keyring availability without user prompts.
- iPhone Wi-Fi discovery and missed-slot retry.
- Alert delivery and daily throttle.
- Settings-artifact comparison.
- Restore to this or another compatible iPhone and post-restore checks.
- For a different target iPhone, complete its initial trust/pairing with this Linux host before the Wi-Fi restore; verify that the restore source UDID and target UDID are handled independently.

No CI result can substitute for these physical tests. Do not claim unattended operation or restore-tested status until the corresponding gates pass.

## 8. Scope and approval boundaries

This branch is a clean rebuild workspace. Existing PRs and historical branches remain unchanged. No merge, installation, systemd activation, real backup operation, device pairing change or mutation of Backup-A/Backup-B is authorised by this plan. Those actions require separate explicit user approval.

## 9. Definition of done

A candidate is ready for user approval only when the production filesystem engine—not an in-memory reference model—passes the mandatory tests; the exact commit has fresh independent reviews; documented limitations are accurate; and the delivered package is byte-identical to the reviewed source. Physical Wi-Fi and restore gates must be clearly separated from simulated test evidence.
