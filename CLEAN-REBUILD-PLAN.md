# Clean Rebuild — Current Architecture Plan

**Status:** implementation and fault-testing in progress; not a release or installation candidate.  
**Current implementation branch:** `implementation/claude-review-remediation`  
**Detailed remediation and acceptance criteria:** `CLAUDE-REVIEW-REMEDIATION-PLAN.md`

This document supersedes the earlier copy-based incremental working-copy design in version 1. The earlier design is retained in Git history as historical context, not as the current implementation target.

## User contract

- Local encrypted iPhone backups on the external SSD; no cloud dependency.
- Two independently identifiable generations: `Backup-A/<UDID>` and `Backup-B/<UDID>`.
- One successful verified backup opportunity every five days; the interval starts after success.
- A/B alternation. The most recently successful slot is the protected recovery anchor; only the older slot may be refreshed.
- Quarterly full refreshes, A then B five days later. The safe A/B alternation can defer a due refresh until that slot is inactive; the actual allowed drift must be documented and tested.
- Warn daily if more than ten days pass without any successful verified backup, whether incremental or full. A successful incremental resets the warning.
- Separately warn at most once every 30 days when either slot's quarterly full refresh is more than 101 days past its last full or its persisted initial full-refresh baseline. This reminder never replaces or suppresses the ten-day any-backup warning or a critical storage warning.
- Below 100 GiB free, storage warning. Below 50 GiB, postpone or stop safely. Full rebuilds require estimated data size plus a safety margin and the 50 GiB reserve.
- Storage warnings retain their own once-per-local-day slot per channel, so a stale-backup or operational notice cannot suppress a low-space warning. When multiple conditions are due together, they are combined. Backup-age and operational warnings are separately throttled daily; the quarterly full-refresh reminder is limited to once every 30 days and is deferred if another daily maintenance notice was already sent.
- Device absence leaves the slot pending. Failed or interrupted work never advances schedule credit.
- Maintain dated records of backup outcomes and identifiable settings-artifact changes, with coverage limitations clearly stated.
- Provide encrypted-backup restore workflow. Claim restore-tested only after a physical compatible-device restore and post-restore checks.
- No iCloud.

## Current A/B update model

Normal incrementals update the older A/B slot in place. The other slot—the latest successful generation—remains untouched and is independently verified as the recovery anchor.

Before an update, the runner persists an internal transaction journal and an on-SSD in-progress marker. The target slot is unavailable for restore and ordinary verification while that marker exists. The incremental writer operates directly on the existing older slot; there is no whole-generation working copy, reflink clone or hardlink copy.

After the writer exits, the runner validates Status.plist, decrypts the encrypted manifest, checks every manifest-listed payload path and expected encrypted size, performs a bottom-up file/directory fsync plus syncfs barrier, publishes a new generation identity, durably commits scheduler state, and only then clears the in-progress marker and journal.

If the writer is interrupted or the target cannot be verified, that slot remains unavailable and must be rebuilt with a full backup before reuse. The other slot remains the protected recovery generation. If the protected anchor is lost or both slots are unusable, writes stop and the state enters operator-required recovery.

A full refresh writes directly into an empty target slot after headroom preflight. It does not create a second candidate copy. This creates a single-anchor window while the older slot is being rebuilt; losing the protected anchor during that window halts all writes and requires operator resolution.

## Write-amplification requirement

The production incremental path must never recursively copy, clone or hash the entire backup generation. It must not invoke the retired `WorkingCopyBuilder`. Ordinary incremental writes consist of the data and metadata that MobileBackup2 actually changes, plus bounded journal and marker records. Payload audit may stat files and check sizes; the durability barrier may fsync files/directories and syncfs, but neither may read/hash the full payload.

The acceptance test must instrument copy/clone operations, count test-writer bytes, capture the protected slot's inode/size/content inventory before and after, and prove that the target directory is updated in place. The old design's recurring full-generation copy—approximately 21.4 TiB/year (about 23.5 TB decimal) for a 300 GiB generation at the five-day cadence—is removed. The intended eight staggered A/B quarterly full refreshes account for about 2.4 TiB/year at that generation size, before actual incremental changes or exceptional recovery rebuilds. Actual full-refresh writes and actual changed backup data remain necessary.

## Implementation boundaries

- `inplace.py` — durable in-place journal, update markers, protected-anchor validation and restart reconciliation.
- `generation.py`, `durability.py`, `storage.py` — generation identity, safe filesystem operations and durability barriers.
- `backup_tool.py`, `verification.py` — MobileBackup2 adapter and encrypted manifest/payload audit.
- `scheduler.py`, `monitor.py`, `alerts.py`, `notifications.py` — cadence, thresholds, per-class alert throttles and delivery.
- `settings_inventory.py`, `settings_audit.py` — supplemental settings artifact inventory and dated audit.
- `restore.py` — explicit-confirmation restore workflow.

The detailed Claude findings, Qodo architecture amendments, failure-state requirements, CI/dependency requirements, diagnostics, repository cleanup, tests and definition of complete are maintained in `CLAUDE-REVIEW-REMEDIATION-PLAN.md`. Gemini's findings will be incorporated into that same acceptance plan.

## Approval boundary

This branch is review and implementation work only. No merge, installation, service activation, real-device pairing, restore, or modification of the user's existing Backup-A/Backup-B data is authorized. Public Git history rewriting is a separate decision because it invalidates published commit and PR references.
