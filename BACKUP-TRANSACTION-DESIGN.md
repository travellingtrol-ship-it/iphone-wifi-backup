> **Historical architecture RFC — superseded.** This document describes the earlier copy/stage/swap design and its original full-backup-age alert wording. It is retained only as design history and is not the current implementation specification. The active design is in `CLEAN-REBUILD-PLAN.md` and `CLAUDE-REVIEW-REMEDIATION-PLAN.md`; the active code is under `src/iphone_backup/`.

# Transaction Protocol Redesign — Architecture RFC v1

Status: proposed design; not implemented or validated.
Baseline reviewed: RC12 commit 641b44bd2310c78cb9c9e1913a1eec0e1640eb90.

## 1. User contract
- Encrypted local iPhone backups only; no iCloud.
- External SSD holds alternating Backup-A and Backup-B generations.
- Incremental opportunity every five days; interval advances only after successful verified backup.
- Full refreshes quarterly and staggered: A then B five days later.
- Preserve the known-good generation until the replacement has been durably committed.
- Below 50 GiB free: postpone. At 50–100 GiB: proceed with a once-daily warning. Below 100 GiB: at most one combined email/iPhone alert per day. At 100 GiB or more: no storage alert.
- More than ten days without a successful full backup: once-daily warning.
- Recovery should support this or another compatible iPhone, subject to platform compatibility and an actual restore test.
- Maintain a dated log of identifiable settings changes; record limitations where changes cannot be inferred.

## 2. Persistence domains
Internal filesystem: scheduler state, transaction journal, lock and logs. External SSD: A/B generations, staging, rollback and retirement paths. This is a recoverable cross-filesystem saga, not one atomic transaction.

Use one versioned internal state document for both scheduler progress and transaction phase. Replace it atomically: write temporary file in STATE_DIR, flush/fsync it, atomic replace, then fsync STATE_DIR. This removes the internal two-file journal/scheduler commit gap. It does not make the SSD and internal disk atomic together.

Never clear internal transaction evidence before validating the expected SSD mount/filesystem identity and reconciling external paths. Never use timestamp equality alone as transaction identity.

## 3. Generation model and incremental safety
Each generation has a persistent UUID identity, device UDID, backup format/tool metadata, timestamps, full/incremental lineage and a verification record. UUID proves directory identity only, not payload completeness.

Full candidates are built in unique staging directories on the same SSD filesystem, verified, then installed while the old generation remains intact.

Incremental tools mutate their destination in place. The preferred design is a safe copy-on-write clone of the active generation, incremental update into that working copy, verification, then atomic replacement while retaining the prior generation. Hardlinks are unsafe if the tool modifies linked files in place. Prove filesystem and tool semantics before using reflinks. If safe copy-on-write is unavailable, use a staged full backup or explicitly weaken the guarantee; never claim interrupted incremental safety without evidence.

## 4. Single transaction state machine
All automatic recovery and operator resolution use one transition engine.

States:
1. PREPARING — transaction ID and intent committed internally; unique staging path reserved.
2. CANDIDATE_READY — staging complete, identity recorded, verification passed.
3. SWAP_INTENT — expected old and candidate identities durably recorded.
4. OLD_PARKED — old active renamed to transaction-specific rollback path; SSD parent directory fsynced.
5. NEW_INSTALLED — candidate renamed to active; SSD parent fsynced.
6. INSTALLED_VERIFIED — active UUID matches candidate and verification passes.
7. COMMITTED — one atomic internal state replacement records transaction ID, committed generation UUID, successful time, scheduler fields and COMMITTED phase. This is the logical commit point.
8. RETIRE_INTENT — rollback generation atomically renamed to transaction-specific quarantine; SSD parent fsynced. From here it is never rollback eligible.
9. RETIRING — quarantine deletion is resumable and idempotent; transaction record remains.
10. DONE — quarantine absent, SSD parent fsynced, then transaction record compacted from internal state.

Before COMMITTED, old generation remains intact and rollback eligible. Rollback validates both candidate and previous UUIDs and the previous generation's verification record; moves candidate to a rejected path; restores previous to active; fsyncs after each rename; then durably records ROLLED_BACK. Ambiguous identities preserve all candidates and require operator resolution.

After COMMITTED, never automatically roll back to the old generation. Keep scheduler credit. Resume quarantine retirement on every invocation until complete. A cleanup failure never erases the transaction record. A quarantined generation is never offered as rollback, even if its UUID marker survives.

## 5. Crash-cut recovery matrix
| Failure cut | Restart rule |
|---|---|
| Before PREPARING commit | No transaction; no-op. |
| During transfer | Keep partial staging. Resume only if device tool guarantees safe resume; otherwise mark incomplete and restart into a fresh path. |
| After candidate verification but before CANDIDATE_READY | Re-verify staging, then persist CANDIDATE_READY. |
| After SWAP_INTENT before rename | Validate active and staging UUIDs, then begin swap. |
| After active-to-rollback rename | Inspect actual names and UUIDs; fsync parent before advancing. Never delete on ambiguity. |
| After candidate-to-active rename | Validate UUIDs, fsync parent, verify candidate. Previous remains intact. |
| After INSTALLED_VERIFIED before COMMITTED | Re-verify and commit, or roll back using independently verified previous generation. Never retire previous. |
| During internal state replacement | Old or new complete JSON is expected. Parse, validate and reconcile; preserve evidence on ambiguity. |
| After COMMITTED before retirement | Scheduler credit stands; persist RETIRE_INTENT and quarantine previous. |
| After quarantine rename before parent fsync | Inspect transaction-specific paths/UUID; sync parent, continue retirement only. |
| During recursive quarantine deletion | Resume deletion. Never roll back from quarantine. Keep transaction record. |
| After deletion before SSD parent fsync | Recheck absence, retry sync, then complete. |
| SSD removed at any stage | Stop SSD operations. Resume only after expected filesystem identity and mount validation. |
| Internal state unavailable/corrupt | Do not mutate SSD. Use validated state recovery or operator-assisted reconstruction. |

## 6. Recovery UX, versioning and concurrency
Read-only inspection reports transaction ID, phase, expected/observed UUIDs, SSD identity, verification level and allowed next actions. Resolution requires the transaction ID and explicit action, rechecks all preconditions under the same lock, and never mutates in dry-run mode.

Normal backup refuses to run while either slot has an unresolved transaction. Schema transitions require a quiesced runner and explicit migration/drain procedure. A runner must reject journals from newer schemas; older code must never silently process a newer journal.

One exclusive lock covers scheduler, transactions, inspection, resolution and garbage collection. Lock contention has a distinct visible status. Missed backups remain pending; five-day cadence starts after successful verification. Quarterly A/B full refreshes retain the five-day stagger. Preflight validates mount identity and required staging reserve before mutation.

## 7. Integrity and restore assurance
Report separate assurance levels: metadata verified; encrypted manifest verified; payload audited (all referenced payloads present and checksummed/decryptable where possible); restore tested (physical restore to compatible device and post-restore checks). Only the last supports a tested restore claim. Current RC12 verifier does not audit every payload and is not a restore test. Record device/iOS/tool versions and restore outcome. Face ID/Touch ID and device passcode are not transferable as ordinary backup data.

## 8. Required tests
Pure state-machine model: enumerate transitions; inject crash after every durable write, rename, fsync, verification and delete boundary; restart from persisted state and filesystem snapshots. Assert: before COMMITTED old generation remains intact; after COMMITTED scheduler credit persists and retirement resumes; quarantine is never rollback eligible; no mismatched UUID path is renamed/deleted; ambiguous states preserve candidates.

Filesystem fault injection: fail state replacement/fsync, every rename and directory fsync, recursive deletion before/after marker removal and arbitrary payload deletion; remove/unmount SSD between preflight and mutations; replace paths with unrelated directories/symlinks; simulate stale temp files, ENOSPC, EIO and read-only remount.

Physical integration gates: real encrypted full backup; disconnect during transfer and retry; prove incremental clone semantics; unattended keyring after reboot; Wi-Fi discovery/retry; SSD removal/reconnect; alert delivery/throttle; controlled settings-change comparison; actual restore to this or another compatible iPhone.

CI mocks cannot prove power-loss persistence, SSD controller cache behaviour, real device restore, or unattended desktop-session behaviour.

## 9. Completed RC12 review findings
CodeRabbit and Qodo both completed reviews of RC12 head 641b44bd2310c78cb9c9e1913a1eec0e1640eb90. CodeRabbit's architecture review rates security architecture risk HIGH (partial coverage) and identifies the premature deletion of previous, unsafe rollback eligibility after partial deletion, and loss of retryable cleanup state after scheduler acceptance.

Qodo reports seven bugs. Confirmed themes include wrong-generation promotion/deletion when directory names are trusted without recorded identity checks; deleting previous before scheduler state commit; reconciliation based only on timestamp equality; partial recursive deletion not being resumable; and recovery paths with inconsistent identity/phase checks. The review also identifies CLI, timestamp, sync-order and test-assertion defects. These findings remain open against RC12.

The RC12 test that asserts previous is deleted by run_backup before main saves scheduler state codifies the unsafe ordering and must be replaced with a commit-boundary invariant test.

## 10. Delivery gates
1. Review and approve this state machine.
2. Implement as one cohesive replacement of RC12 transaction/recovery logic.
3. Complete crash-cut model and filesystem fault-injection suites.
4. Pass CI and inspect the exact tested commit.
5. Obtain fresh CodeRabbit and Qodo reviews of that exact commit; address valid findings.
6. Obtain Gemini and Claude architecture reviews only if authenticated integrations are available; record unavailable channels honestly.
7. Only after the final reviewed candidate exists, create HANDOVER.txt and a standalone script byte-identical to the reviewed source.
8. Keep the branch unmerged and the system uninstalled until the user separately approves the next stage.

## 11. Architecture review amendment — 2026-12-16

Review evidence on the original RFC commit `0358c123402c62b3b900abba61642d04d3b25a84`:
- CodeRabbit completed an architecture review (review submitted 2026-12-16 08:52:53 UTC; four unresolved inline findings: three Major, one Minor). Its summary rated architecture risk Low, but that aggregate label does not override the concrete crash-consistency findings below.
- Qodo completed a review on the same commit (comment 2026-12-16 08:48:11 UTC): zero bugs, rule violations or requirement gaps reported.
- Qodo's clean result is independent evidence, not proof that the RFC is correct. CodeRabbit's four actionable findings are accepted into this amendment. No implementation has been changed.

### 11.1 Candidate durability is a commit prerequisite
The earlier parent-directory fsync requirement is insufficient. A directory fsync persists namespace changes; it does not necessarily flush every candidate file's data or every nested directory entry.

Before COMMITTED, perform a candidate durability barrier on the mounted target filesystem:
1. Walk the complete candidate without following symlinks; reject unexpected file types, path escapes, missing entries and identity changes.
2. Open and fsync every regular payload file after the backup writer has closed it; fsync directories bottom-up, including the candidate root and relevant parent directories.
3. Request the filesystem-wide durability operation available on the supported Linux/filesystem combination (for example syncfs) and fail closed on any error.
4. Re-read and validate candidate identity and required verification evidence after the barrier.
5. Record the barrier method, filesystem type, completion time and result in the transaction evidence before allowing COMMITTED.

This is an operating-system/filesystem durability barrier, not a guarantee against every SSD firmware or power-loss-protection failure. Supported filesystems and mount options must be explicit; unsupported or unverifiable configurations cannot pass the production gate. The previous generation remains intact if any barrier step fails.

### 11.2 Revalidate after COMMITTED, before every retirement attempt
COMMITTED means the scheduler credit and candidate generation identity have been atomically recorded internally. It does not authorise blind deletion.

On every initial or resumed retirement attempt:
- Validate the expected SSD mount/filesystem identity.
- Validate that active is the exact committed candidate UUID and transaction ID.
- Re-run the required verification level and confirm its recorded evidence corresponds to that candidate.
- If the active candidate is missing, mismatched, unreadable or fails verification, preserve the rollback generation/quarantine and enter NEEDS_OPERATOR. Do not automatically roll back and do not delete anything.
- Only after these checks may the rollback generation be atomically renamed into a transaction-specific quarantine. Once quarantined it is logically retired and never rollback-eligible.

The check and the retirement rename occur under the same exclusive lock. The protocol must still handle external removal or I/O failure between operations by stopping and retaining transaction evidence.

### 11.3 Explicit durable rollback sub-state machine
Replace the single implicit rollback operation with recorded, restartable phases:
- ROLLBACK_INTENT: record transaction ID, expected candidate UUID, expected previous UUID and exact paths.
- CANDIDATE_REJECT_INTENT: persist intent before moving active candidate to rejected.
- CANDIDATE_REJECTED: after rename, fsync SSD parent and record observed UUID/path.
- PREVIOUS_RESTORE_INTENT: persist intent before moving previous back to active.
- PREVIOUS_RESTORED: after rename, fsync SSD parent and record observed UUID/path.
- ROLLED_BACK: atomically persist final rollback result and scheduler state that leaves the failed full refresh pending.

On restart, reconcile each cut from both journal and observed paths:
- If candidate is already at rejected and previous remains at rollback path, validate both UUIDs and continue restore.
- If previous is active and candidate is rejected, validate active previous UUID and candidate rejected UUID, then record ROLLED_BACK.
- If a rename happened but its phase write did not, infer progress only when the exact expected UUIDs and unique paths make the state unambiguous; fsync the parent before recording the inferred phase.
- If identities are absent, duplicated, mismatched or paths conflict, preserve every extant path and enter NEEDS_OPERATOR. Never guess based on directory names alone.

Each rename is preceded by a durable intent and followed by a parent-directory fsync before advancing the journal. Tests must inject crashes immediately before and after each rename and each phase write.

### 11.4 Storage reserve is monitored during transfer
Preserve the preflight reserve check and monitor free space throughout both full and incremental transfers. If available space crosses below 50 GiB during a transfer:
- Request a controlled stop from the backup subprocess and wait for it to exit; escalate only through the defined process-group shutdown protocol.
- Mark the candidate incomplete and never promote it.
- Preserve the existing active and previous generations; retain or quarantine partial staging under an identifiable incomplete transaction for later cleanup.
- Record the interruption and alert through the shared once-daily alert throttle.
- Recheck free space before any retry.

At 50–100 GiB, transfers may proceed under the existing warning policy, with monitoring continuing. The 100 GiB alert threshold and once-per-day combined email/iPhone alert remain unchanged.

### 11.5 Revised commit and recovery invariants
1. No candidate becomes COMMITTED until payload and directory durability barriers and the required verification have succeeded.
2. Before COMMITTED, the previous known-good generation remains untouched and independently recoverable.
3. After COMMITTED, scheduler credit remains; retirement is conditional on revalidating the exact active candidate each time.
4. A failed post-commit validation preserves the previous generation and requires operator resolution; it never triggers automatic rollback.
5. Quarantine is never a rollback source; partial deletion is resumable garbage collection only.
6. Every rollback namespace mutation has a durable intent, identity validation, parent fsync and restart rule.
7. Below 50 GiB during transfer, stop safely and preserve all known-good data.
8. Any ambiguous cross-domain state fails closed: no destructive SSD mutation.

### 11.6 Revised design gate
This amendment materially changes the RFC. Request a fresh architecture-only review from both CodeRabbit and Qodo against the new head. Implementation must wait until those reviews are complete and their valid findings are incorporated. The implementation must provide evidence that the actual backup tool's file-close semantics and the selected filesystem permit the specified durability barrier; otherwise the design must use a different verified mechanism or explicitly narrow its assurance claim.
