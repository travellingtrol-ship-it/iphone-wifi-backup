# Claude review remediation — architecture and acceptance plan

**Status:** implementation plan; no installation or merge is authorized.  
**Reviewed baseline:** `10c1bdd8e2741ab91edbf5b99809e886535b3336`, plus the ten-day successful-backup alert correction from PR #20 (`023fc802f2909ace9f06c42e5150cf04a7b8eebc`).

This plan turns every actionable Claude finding into an implementation requirement. Gemini's findings will be added to this plan before the remediation is declared complete.

## 1. Eliminate per-run whole-generation copying

### Required operating model

The two A/B directories are two independent recovery generations. At any time after the initial bootstrap, one is the most recently successful generation and is the protected recovery anchor; the other is the older generation selected for refresh.

- A normal incremental run writes directly into the older, inactive slot using the existing MobileBackup2 incremental semantics.
- The most recently successful slot is never the incremental writer's destination.
- The protected slot is verified before an in-place update begins and is not renamed, copied, truncated, or otherwise mutated during that run.
- A slot marked as updating or whose update did not complete verification is not a valid restore source.
- A failed/interrupted update leaves the protected slot intact. The damaged slot is rebuilt with a full backup on its next attempt; it is never resumed incrementally from an uncertain partial state.
- A quarterly full refresh replaces the older slot only. The other slot remains the recovery anchor.
- The initial A and B full backups establish the first two independently verified generations. No incremental operation is allowed until both slots have a verified generation.

### Durable in-place transaction protocol

1. Acquire the single runner lock and validate the external filesystem identity.
2. Identify the slot being refreshed and independently verify the other slot as the protected anchor.
3. Persist an internal transaction journal with transaction ID, target slot/path, prior generation UUID, expected new generation UUID, mode (incremental/full), boot ID and writer state.
4. Publish and fsync an on-SSD in-progress marker in the target generation. All verification, restore, adoption and status paths must treat a generation with this marker as unavailable.
5. For an incremental, run MobileBackup2 against the existing target directory. For a full refresh or recovery from an interrupted/failed update, safely retire only the target slot's old contents and run a full backup into a fresh target directory.
6. Monitor free space independently of notification delivery. If free space crosses the 50 GiB reserve, request bounded writer shutdown and confirm/reap the writer before treating the target as incomplete.
7. Verify the completed backup, including Status.plist semantics and manifest-listed payload existence/size. Then perform a durability barrier: fsync every regular payload file and directory bottom-up, fsync the generation root, and call syncfs on the validated SSD. This is a metadata/durability walk, not a content hash or full data read.
8. Atomically replace the generation marker with a new generation UUID and transaction ID, retaining the previous UUID as parent for an incremental. Fsync the marker file and containing directory.
9. Re-verify the new marker and backup, then durably update scheduler state. The transaction journal remains authoritative until the scheduler update and in-progress marker removal are both durable. Only then may the journal be removed.
10. On restart, reconcile the journal, in-progress marker, generation marker and scheduler state by transaction ID and UUID. While a journal exists, it is the transaction authority. A matching new marker plus successful verification means finish scheduler commit idempotently. An old/missing marker or interrupted writer means the target is dirty and must be rebuilt full. With no journal, scheduler last_slot/last_success identifies the latest committed slot; its marker must match. Any disagreement is NEEDS_OPERATOR, never a guess.
11. Before an in-place update, walk both slots and reject any regular file with st_nlink != 1. This rules out hardlinks from the writable target into the protected slot. The protected slot's device/inode/size inventory must be captured before the run and checked unchanged afterwards.

### Full refresh and loss-of-anchor behavior

A full refresh writes directly into an empty target slot after the older slot has been selected and the other slot has been verified as the protected anchor. It does not create a second candidate tree or use copy/swap. The target's old contents are removed only after the durable transaction journal records the intent. The in-progress journal marks the target unavailable until a full backup is verified and committed.

This deliberately creates a single-anchor window while the older slot is being rebuilt. If the protected anchor fails verification or disappears at any point, stop all writes, mark NEEDS_OPERATOR, and send a critical operational alert. The initial bootstrap (before the first verified A exists) is the only case where no protected anchor exists; only a full A is allowed.

If both slots are unusable, do not attempt an incremental or automatic cleanup. Enter NEEDS_OPERATOR, preserve all remaining data, alert, and require an explicit full-recovery decision.

### Low-space and interrupted-transfer policy

Before starting a full rebuild, estimate required space from the protected generation's payload size plus a configurable safety margin, then require that estimate plus the 50 GiB reserve. If headroom is insufficient, postpone without starting the writer. A low-space preflight postponement does not count as a failed writer attempt and does not increase retry backoff.

If free space crosses 50 GiB during a writer, request bounded shutdown. The target is dirty and unavailable; the protected anchor remains untouched. The next attempt is a full rebuild, but it must pass the same headroom preflight first. Repeated low-space postponements therefore create no repeated full writes.

An interrupted Wi-Fi incremental also makes the target dirty and requires a full rebuild. This is a conservative recovery choice, not a normal-run path. Track and report how often it occurs; physical acceptance must measure real interruption frequency and ensure the anchor remains valid.

The protocol must be tested at every crash cut, including loss of power between every durable write, marker replacement, state update and marker removal. The tests must prove the protected slot's bytes and identity remain unchanged.

### Write-amplification acceptance

The production incremental path must contain no recursive whole-generation copy, reflink clone or full-tree content-hash pass. It must not call `WorkingCopyBuilder.build`, `shutil.copytree`, a shell copy command, or a clone ioctl. Payload verification may stat every manifest-listed file and check its expected encrypted size; the durability barrier may fsync files/directories and syncfs, but neither operation may read/hash the whole payload.

Measure write amplification rather than relying only on helper names: run an incremental against a known-delta fixture while auditing subprocess and filesystem copy/clone operations, counting bytes written by the test writer and runner, and capturing the protected slot's inode/size/content-hash inventory before and after. The test must prove that only the fixture's changed bytes plus bounded metadata/journal records are written, and that the protected slot is byte-for-byte unchanged.

For a 300 GiB generation, the old design copied roughly 300 GiB per five-day incremental (about 73 runs/year, approximately 21.4 TiB/year before other writes). The replacement must remove that systematic term. Full refreshes remain full writes (two staggered refreshes per quarter), and the actual changed data remains a write cost; no software can guarantee a fixed total write ceiling independent of how much the phone's data changes. Acceptance is therefore measured by proving that an ordinary incremental does not copy or rewrite the existing generation as a whole.

## 2. Alert correctness

- The ten-day warning measures time since **any** successful verified backup, incremental or full. A successful incremental resets the clock.
- The quarterly full-refresh schedule is separate and does not trigger a daily overdue warning.
- A low-storage warning must never be suppressed by a stale-backup warning. Keep independent daily delivery state per alert class and per channel, with explicit critical priority for below-50-GiB storage.
- Add a separate, non-daily status/operational warning when a scheduled quarterly full refresh has materially slipped; the ten-day no-success warning remains independent.
- Delivery failures must be retried without blocking the storage monitor.

## 3. Failure handling and operator visibility

- Add bounded exponential backoff with jitter for repeated device/backup/verification failures. A pending slot remains pending; backoff must not silently advance the five-day success clock.
- Send daily warnings for prolonged absence of a successful backup and for persistent operator-blocked states, including `NEEDS_OPERATOR`, audit-pending and missing notification configuration. Avoid alert storms by using per-class/per-channel daily throttles.
- Preserve structured failure reason, attempt count, next retry time and last error in durable state and logs.
- Distinguish temporary device absence, low-space postponement, backup-tool failure, verification failure, and operator-required recovery in CLI status and exit codes.

## 4. Verification

- Validate required `Status.plist` fields and consistency with the expected device/backup state.
- For every manifest-listed payload file, verify safe relative path resolution, existence, regular-file type, and plausible/exact size where the manifest format provides it. Reject traversal, symlinks, special files and paths escaping the generation root.
- Keep the assurance level honest: manifest verification and payload audit are distinct. Do not claim physical restore verification until a real compatible-device restore has succeeded.
- Avoid redundant manifest decryption. Share one verified manifest inventory within a verification operation where possible. The normal incremental path verifies the protected anchor once and the new candidate once; settings inventory reuses the candidate's open manifest. The inactive target's last committed marker is trusted as evidence that it passed verification, then the updated candidate receives a fresh payload audit. A non-empty inactive slot with a missing or mismatched marker is preserved for operator review.

## 5. Dependencies and CI

- Declare every runtime dependency actually imported, including `packaging` if used directly.
- Pin the supported `pyiosbackup` version and all runtime dependencies through a reproducible lock/constraints file.
- CI must install the pinned runtime dependency set (not `--no-deps`), then run tests against those real libraries.
- Add a compatibility test for the exact pymobiledevice3 CLI/API entry points and the pyiosbackup interfaces used by production verification.
- Keep unit tests, real-library integration tests and physical-device acceptance tests clearly separated.

## 6. Supplemental settings audit

- Settings audit must never prevent a verified backup from being scheduled or completed.
- Audit may read only a committed, verified generation and must never inspect a slot while it is marked in progress.
- Audit failures must be durably recorded as incomplete, reported through the alert system and retried independently.
- Audit completion must be idempotent across crashes and must not duplicate records for one generation.
- The audit remains supplemental and must not gate backup recovery or scheduler progress.

## 7. Storage monitoring and notifications

- The 30-second storage probe must not synchronously send email or push notifications.
- Probe and enforce the reserve first; enqueue a notification event for a separate bounded dispatcher.
- A notification timeout or outage must not delay SIGINT/SIGTERM/SIGKILL shutdown or the next disk-space check.
- Preserve critical low-space notifications and retry failed channels independently.

## 8. Operational diagnostics and unattended startup

- Capture pymobiledevice3 stdout/stderr into bounded, rotated logs in the internal state directory, with secrets redacted and no password in argv or logs.
- Preserve useful subprocess exit diagnostics and classify common errors.
- Add preflight diagnostics for Secret Service availability, user D-Bus session and keyring lookup. Do not claim unattended boot operation until it is physically tested.
- Physical acceptance must test Wi-Fi discovery without a passcode prompt, unlocked keyring at service start, missing user session, service restart, writer shutdown and restore.

## 9. Repository cleanup and privacy

- Remove obsolete root-level runner, launcher, duplicate service/timer files and tests that target the retired implementation. Retain one unambiguous supported entry point and one authoritative pair of systemd units.
- Normalize UDID comparisons with `casefold()`.
- Remove unused state fields and dead helper functions.
- Audit every current file and public history for device UDID, private home paths, IP addresses, email addresses and tokens.
- History rewriting is a separate, potentially disruptive operation. Do not rewrite published history or invalidate existing PR/commit references without explicit approval.

## 10. Simplicity and testability

- Keep the A/B safety invariant explicit: only the older slot may be modified; the latest verified slot is protected.
- Remove the full-generation copy-and-swap machinery from the normal incremental path once the in-place protocol is implemented and crash-tested. Retain only recovery machinery that is still required.
- Add deterministic fault-injection tests for all in-place transaction boundaries and filesystem errors.
- Add a write-amplification regression test that fails if the incremental path invokes a tree-copy routine or writes a generation-sized duplicate.

## Definition of complete

Claude's findings are complete only when each section above is implemented, covered by relevant tests, independently reviewed on the exact final commit, and documented accurately. Gemini's findings will be incorporated before the final review request. No merge, installation, device pairing, or modification of the user's existing backups is authorized by this plan.


## Qodo architecture-review amendments

Qodo agreed that the A/B in-place direction removes the systematic whole-generation copy cost, and identified additional requirements incorporated above:

- A bottom-up fsync + syncfs durability barrier must precede the generation-marker commit.
- The journal is authoritative while a transaction is open; scheduler `last_slot`/`last_success_at` is authoritative only when no transaction exists. Reconciliation must never guess when they disagree.
- Both slots must be checked for hardlinks before any in-place writer starts.
- The no-valid-anchor case must enter `NEEDS_OPERATOR`, alert, and preserve remaining data.
- The one-anchor window during a full refresh is an explicit accepted risk; losing that anchor halts writes and requires operator recovery.
- Full rebuilds must pass a headroom preflight based on the protected generation size plus a safety margin and the 50 GiB reserve. Low-space preflight postponements do not increase failure backoff or start a writer.
- Interrupted incremental updates require full rebuild of the target, but this is an exceptional recovery path whose frequency must be measured, not a recurring five-day copy.
- Settings audit reads only committed generations.
- Status.plist completion requires `SnapshotState == "finished"`; while a slot is in progress it is unavailable.
- The write-amplification test must instrument copy/clone calls, count bytes written, and prove the protected slot's inode/size/content inventory is unchanged. The guarantee is about removing the recurring whole-generation copy, not claiming zero full-backup writes.

Qodo also noted that a CLI compatibility check should not accidentally execute a different global installation, that the pyiosbackup version should have one source of truth, and that the test extra must be confirmed. The compatibility test now introspects the command object imported from the installed pymobiledevice3 package (rather than a PATH-resolved executable), reads the pyiosbackup pin from pyproject.toml, and asserts that the CI test extra exists.
