# Round 16 — Restore Acceptance Plan

Status: planning only. No installation, device pairing, backup operation, or restore has been performed.

## Safety invariants

- Keep `implementation/clean-rebuild-v1` unchanged; all Round 16 work stays on `round-16-restore-acceptance`.
- Never use a phone containing important or irreplaceable data for acceptance testing.
- Never overwrite, rename, delete, or otherwise mutate Backup-A or Backup-B during preparation.
- Preserve at least one independently usable accepted backup throughout any later live test.
- A WIP, interrupted, or incompletely verified generation is not an accepted restore point.
- Do not install on the laptop until all five required reviewers (Qodo, CodeRabbit, ChatGPT, Claude, Gemini) have approved and the code has been proven safe.
- Do not perform a physical restore, sign receipts, or change device trust/pairing as part of this planning stage.
- A successful CI run is not evidence of a physical restore.


## Mandatory USB-backup non-interference gate

The first real Wi-Fi backup must be completely separate from every pre-existing USB-created iPhone backup, including backups of the same source iPhone and backups of any other iPhone.

Before any device pairing or real backup operation:

- Record the configured Wi-Fi system `backup_root` and resolve its canonical path and filesystem identity.
- Use a dedicated, newly created Wi-Fi backup root for the first live test. It must not be the same as, inside, or an ancestor of any existing USB backup directory. Do not point the Wi-Fi system at the USB backup root, a MobileSync/Backup directory, or any directory containing USB backup data.
- Confirm source and destination paths by canonical path and filesystem identity immediately before the first run. If any path is ambiguous, overlapping, mounted unexpectedly, or cannot be proven separate, stop.
- The Wi-Fi run must use the explicitly configured phone UDID, while writing only inside the dedicated Wi-Fi backup root.
- Never run cleanup, migration, adoption, restore, or transaction-recovery commands against a USB backup root.

The first live backup is therefore a new isolated Wi-Fi backup, not an incremental continuation of a USB backup. Connection method alone is not an isolation boundary; filesystem namespace separation is mandatory.

## Offline code-review findings

- The writer command receives an explicit destination beneath the configured Wi-Fi `backup_root`; it does not rely on the operating system's default USB/iTunes backup directory.
- The runner writes its device generation beneath `backup_root/Backup-A` or `backup_root/Backup-B`. Its rollback, rejection, quarantine, and transaction paths are also rooted beneath that same configured Wi-Fi root.
- Configuration and runtime storage guards require the Wi-Fi root to be beneath the selected external SSD mount and validate the mounted filesystem identity.
- The code cannot discover every arbitrary USB backup location chosen by a user or another application. Therefore, the dedicated Wi-Fi root must be selected so it is not the same as, inside, or an ancestor of any existing USB backup directory. The application does not currently prove that relationship automatically.
- Restore review confirms that accepted slots are freshly PAYLOAD_AUDIT-verified under the operation lock; restore requires explicit slot and generation UUID, exact target-UDID confirmation, and an additional confirmation when only one accepted backup exists. It creates a private read-only snapshot on the internal disk, verifies that snapshot, re-discovers the target over Wi-Fi, and invokes restore using the snapshot rather than the live source.
- Automated restore tests cover explicit slot choice, one-backup confirmation, rejection of manifest-only generations, exact target confirmation, and preserving the source backup by restoring from a private snapshot. No physical restore has been performed.

## Acceptance stages

### Stage 0 — Repository and test evidence (non-destructive)

- [x] Create this branch from the merged integration commit.
- [x] Confirm the integration branch and squash commit have identical trees.
- [x] Confirm post-merge Python CI succeeded (474 tests).
- [ ] Record the exact Round 16 starting SHA and current CI run URL in the execution record.
- [x] Review restore code, CLI confirmation flow, snapshot handling, and restore-specific tests against the documented safety invariants.
- [ ] Run no device-facing command during this stage.

### Stage 1 — Offline restore-path review and automated tests

- [x] Trace the complete restore path from explicit slot selection through fresh PAYLOAD_AUDIT, private snapshot, target-UDID confirmation, Wi-Fi discovery, and restore invocation.
- [ ] Verify refusal paths: no slot selected; stale/mismatched generation UUID; mismatched target UDID; only-backup confirmation absent; invalid/unaccepted slot; active operation lock; insufficient internal snapshot space; source mutation or unsafe filesystem entry.
- [ ] Verify the source generation is never modified by restore preparation and the private snapshot is cleaned safely on success and failure.
- [ ] Add or improve tests only for concrete gaps found in that trace.
- [ ] Run the full suite and review CI results; fix only demonstrated failures or safety/correctness defects.

### Stage 2 — Independent review gate

- [ ] Obtain explicit approval from Qodo.
- [ ] Obtain explicit approval from CodeRabbit.
- [ ] Obtain explicit approval from ChatGPT.
- [ ] Obtain explicit approval from Claude.
- [ ] Obtain explicit approval from Gemini.
- [ ] Resolve every substantive safety or correctness finding.
- [ ] User explicitly authorizes any laptop installation separately.

No laptop installation is permitted before every item above is satisfied.

### Stage 3 — Controlled physical acceptance (separate user authorization required)

Prerequisites:
- A spare/test iPhone with no important data, or a device explicitly designated for destructive testing.
- A compatible iOS version and documented target UDID.
- A separately preserved, independently verified accepted backup; do not make the only accepted backup the test subject.
- Confirmed recovery path for the test device and explicit user authorization for the destructive restore.

Test sequence:
1. Create a test backup using non-important test data only, on an isolated test backup root.
2. Verify it reaches PAYLOAD_AUDIT and record the generation UUID, slot, source UDID, tool versions, and timestamps.
3. Confirm the restore listing shows only eligible accepted generations and does not auto-select one.
4. Invoke restore only with explicit slot, generation UUID, target UDID, and repeated target-UDID confirmation.
5. Verify the source backup and its peer remain unchanged.
6. Verify restored device setup and a documented set of non-sensitive test artifacts.
7. Record pass/fail evidence, logs with secrets redacted, device/iOS compatibility, and any limitations.

A physical restore is destructive to the destination and must not be attempted on a phone containing important data. If a safe test device or independently preserved backup is unavailable, stop; do not substitute a real-data phone.

## Required execution record

| Field | Value |
|---|---|
| Round 16 starting commit | To be recorded |
| Test commit(s) | None yet |
| CI run and result | Post-merge baseline: 474 passed; new branch run pending |
| Reviewer approvals | Pending |
| Laptop installation | Not performed |
| Device pairing/trust changes | Not performed |
| Physical restore | Not performed |
| Backup-A / Backup-B mutations | None performed |

## Exit criteria

Round 16 is not complete until the offline review and automated tests pass, all five reviewers approve, the user separately authorizes installation, and a controlled physical restore succeeds with documented post-restore checks. Do not describe the software as restore-tested before that final gate.
