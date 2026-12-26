# Encrypted iPhone Wi-Fi Backup for Linux — Clean Rebuild

**Status:** implementation and automated-test phase; draft pull request, not approved for installation.  
**Platform target:** Ubuntu 26.04, Python 3.12, systemd user services.  
**Backup engine:** `pymobiledevice3` MobileBackup2 with `pyiosbackup` encrypted-manifest verification.

## About this project

I am not a programmer. I wanted a working solution for my own iPhone backups and am sharing the code publicly so it cannot be patented or otherwise abused. Independent reviews are welcome. All usage is at your own risk: I do not guarantee this is a safe way to back up personal data. See `LICENSE`, `LICENSING.md` and `LEGAL-NOTICE.md`.

This branch is a clean implementation in `src/iphone_backup/`. It does not use the previous runner as its implementation foundation.

## Intended backup policy

- Two independently identifiable generations: `Backup-A/<UDID>` and `Backup-B/<UDID>`.
- One successful backup every `backup_interval_days` (default five); the next interval starts only after a committed, verified backup.
- Alternate A/B target slots. During an update, the selected slot is work in progress and is not a backup; the other slot remains the fully verified, independently restorable backup.
- At least one fully operational backup is preserved throughout every ordinary update. The non-target slot is never written, retired or deleted as part of the run.
- Full A refreshes follow the fixed quarterly calendar grid anchored to the first Full A. A delayed Full A does not move later quarterly dates.
- Full B follows five days after the actual completion of Full A, including when Full A is late. At initial bootstrap only, Full A and Full B run immediately one after the other; bootstrap Full B does not trigger another Full B five days later.
- Ordinary backups are incremental; the writer updates the target slot's accepted directory in place using `pymobiledevice3`. The previous target generation is work in progress while it is being replaced. Reflinks and hardlinks are not used.
- An empty, sparse or incomplete target is not trusted as an incremental base: the runner forces a full backup when accepted lineage is unavailable, and `pymobiledevice3` promotes incomplete local backup metadata to a full backup.
- A missed device window leaves the selected slot pending; the five-minute systemd timer retries Bonjour discovery.
- Below 100 GiB free, send one daily storage warning through both configured channels. Below 50 GiB, postpone or stop the transfer.
- Send a separate daily alert when no successful verified backup has been recorded for more than ten days. Full-refresh overdue alerts use a fourteen-day grace period after the applicable staggered due date.
- Keep a dated, hash-only log of identifiable preference/configuration artifact changes. A committed generation's audit identity is persisted with the commit. If an allowlisted artifact cannot be read, the log records an explicit incomplete-audit event, preserves the last successful snapshot, and allows later backups to proceed. Audit history rotates into bounded, durable segments.
- No iCloud dependency.

## Implementation components

The package is split by responsibility:

- `config.py` — strict TOML configuration and path validation.
- `device_discovery.py` — paired-UDID Bonjour discovery.
- `backup_tool.py` — monitored `pymobiledevice3` subprocess, bounded shutdown escalation and free-space checks.
- `runner.py` and `transaction.py` — in-place A/B writes, WIP recovery, verified fallback protection and durable commit.
- `verification.py` — encrypted-manifest decryption into an in-memory SQLite database, with deterministic connection cleanup and device-identity checks.
- `generation.py`, `durability.py`, `storage.py` — generation markers, filesystem identity and durability barriers.
- `transaction.py` — journalled PREPARING, candidate registration, promotion, rollback, retirement, recovery and phase-aware operator resolution.
- `scheduler.py`, `monitor.py`, `alerts.py`, `notifications.py` — cadence, thresholds, daily alert throttles, email and authenticated ntfy push.
- `settings_inventory.py`, `settings_audit.py` — hashes of selected settings artifacts; preference values are not stored.
- `restore.py` — explicit-confirmation restore through the pymobiledevice3 Python API, retrieving the encryption password from Secret Service rather than process arguments.
- `runner.py`, `cli.py` — orchestration and command-line interface.

## Verification levels and limitations

Acceptance now requires `PAYLOAD_AUDIT`, not merely an encrypted manifest or a writer-exit receipt. Before the receipt is written, the candidate verifier decrypts and enumerates the manifest, resolves every regular-file entry by its 40-character file identifier to the MobileBackup2 payload path `<first-two-id-characters>/<file-id>`, opens each payload without following symlinks, requires a single-link regular file on the backup filesystem, decrypts it, and compares the plaintext length with the manifest's recorded size. It also inventories the two-character payload directories and rejects missing, extra/orphan, symlinked, hard-linked or special payload entries. An unresolved identifier or unsafe path fails the whole audit; no entries are silently skipped.

The completion receipt now also carries a per-payload SHA-256 map computed during the same plaintext-decryption pass as PAYLOAD_AUDIT. Receipts without this map are rejected. On later verification, the freshly computed map is compared with the receipt; this detects a payload that changed after the receipt was written. It is a consistency check, not cryptographic authentication, and it does not prove that the writer originally wrote the correct bytes. A local actor who can modify the backup directory can forge a matching receipt. A physical restore onto a reset/new iPhone remains a separate acceptance test and has not yet been performed; that hardware restore remains the correctness proof.

A second full payload audit runs after receipt publication. Generation markers record `PAYLOAD_AUDIT` evidence and filesystem-durability evidence. Before an ordinary in-place update begins, the non-target A/B slot is freshly verified to PAYLOAD_AUDIT standard. If it is missing, damaged, or fails verification, the runner refuses to modify the target slot. The first Full A during initial bootstrap is the only exception to the verified-peer requirement because no accepted backup exists yet. It may create an empty A target, but if `Backup-A/<UDID>` already contains data and no accepted peer exists, the runner refuses to delete or replace it and requires operator reconciliation. The immediately following bootstrap Full B requires accepted A.

The settings audit records file-level additions, removals and content-hash changes under selected HomeDomain, RootDomain and AppDomain preference/configuration paths. It is not a universal iOS settings history and does not record preference values.

Restore is manual and never starts automatically after a backup. Running `iphone-backup restore` without `--slot` displays the accepted A/B slots, their dates and verification levels, then stops without restoring. The operator must explicitly re-run with `--slot A` or `--slot B`; the latest accepted slot is never auto-selected, and the previous accepted slot remains selectable. If only one accepted backup is available, add `--confirm-only-backup` to confirm that sole choice. Each slot's eligibility depends only on that slot's own generation marker and a fresh PAYLOAD_AUDIT verification; a pending or failed attempt in the other slot does not veto an otherwise accepted generation.

Before restore, the chosen generation is freshly verified to PAYLOAD_AUDIT level, copied to a private temporary directory on the internal disk, and verified again from that read-only snapshot. Later changes to the external generation cannot alter the restore source. This requires enough free space on the internal disk for a complete temporary copy; restore stops safely if that space is unavailable. The destination UDID must be repeated as confirmation. A failed/incomplete backup transaction does not itself block restoring the other accepted slot; the shared operation lock and full audit still apply. **No physical restore has yet been performed.**

## Configuration

Copy `backup.toml.example` to:

```text
~/.config/iphone-backup/config.toml
```

Replace the placeholders with the actual iPhone UDID, external SSD filesystem UUID, mountpoint, backup root and virtual-environment executable. The state directory and lock file belong on the internal disk. Keep the private configuration out of version control.

The encryption password is retrieved from GNOME Secret Service using the configured service name and device UDID. Email and iPhone push settings are configured together. For push, the iPhone must have the ntfy app subscribed to the configured private topic, and its token is stored separately in Secret Service.

The service has no arbitrary whole-run start deadline; the backup writer itself has a configured timeout and bounded shutdown. The systemd user service calls a stable shim at `~/.local/bin/iphone-backup`, independent of the chosen virtual-environment location. During the eventual installation, the setup step must create that shim pointing to the selected environment's `bin/iphone-backup` executable. Changing the environment later requires updating the shim.

## First-run cutover and operator recovery

When an existing A/B backup root is present but the new host journal is absent, the unattended runner refuses to initialize an empty journal over that data. This prevents a lost journal from being mistaken for a fresh installation.

After independent review and explicit installation approval, initialize the replacement by confirming both the configured device and the canonical backup-root path:

```bash
iphone-backup --config ~/.config/iphone-backup/config.toml initialize \
  --confirm-device-udid "<configured-iphone-udid>" \
  --confirm-backup-root "<canonical-backup-root>" \
  --confirm-writer-stopped
```

If the old runner's schema-1 `state.json` still exists at the configured state location, add
`--archive-legacy-state` to that command. The new runner validates the old scheduler timestamps,
preserves the original file as `state.json.legacy.<id>`, and imports the last-success/full-backup
history. It refuses to archive an unrecognized or corrupt journal. Before initialization, stop and disable the legacy systemd timer and service, then independently
confirm that no legacy backup writer process remains. The replacement does not stop or disable the
old scheduler for you; `--confirm-writer-stopped` is an operator attestation, not an automatic
process check of the legacy service.

This option is only for a confirmed-stopped legacy runner.

Initialization validates the SSD identity and the A/B directory layout, and verifies any existing A/B generations. Backups created before the completion-receipt requirement cannot be adopted because they have no `.backup-complete.json`. Receipts created before the per-payload-hash requirement are also rejected because they have no `payload_hashes` map. To migrate from either older format: choose a new backup root (for example a new folder on the SSD). You must also point the configuration at a NEW internal state directory (a fresh state_directory path, and its own lock file), not the one used by the previous implementation. If the old state directory is reused, initialization refuses because the existing transaction journal from the old implementation still governs that directory. Keep the previous configuration and state files together for reference, and use a fresh state_directory + lock_path for the new instance. Initialize the journal pointing at the new root, run one full backup, confirm it succeeds, and only then retire the old backup root. Initialization never deletes backup payload data.

For a transaction that later enters `NEEDS_OPERATOR`, `status` reports its transaction ID and the phase that required intervention. The explicit resolution command requires the transaction ID twice:

- `--action rollback` is available only before commit and independently verifies the previous generation before restoring it.
- `--action resume` is available only after commit; committed data is never rolled back.
- `--action confirm-writer-stopped` is for the narrow crash window where startup began but the process-group ID was not persisted. It requires the operator to independently establish that the writer has stopped; the next run then revalidates the candidate or removes only unmarked staging.

```bash
iphone-backup --config ~/.config/iphone-backup/config.toml resolve \
  --transaction-id "<transaction-id>" \
  --confirm-transaction-id "<transaction-id>" \
  --action rollback
```

A committed transaction must use `--action resume` after the underlying verification problem is corrected.

A merge-base (pre-receipt) journal can leave an unapplied swap with a staged candidate that has no completion receipt. Under strict PAYLOAD_AUDIT acceptance, that legacy journal cannot be cleared with `abandon-unapplied-swap`; migrate it using the documented fresh-root procedure with a new backup root and a new internal `state_directory`. For supported receipt-era journals, abandonment intent is persisted before candidate deletion so an interrupted deletion can be retried. The active predecessor is verified and left untouched.

## Commands

After the package is installed in the dedicated Python environment and the private configuration is prepared:

```bash
iphone-backup --config ~/.config/iphone-backup/config.toml status
iphone-backup --config ~/.config/iphone-backup/config.toml run
iphone-backup --config ~/.config/iphone-backup/config.toml verify --slot A
```

A restore is destructive to the destination device and requires the exact target UDID twice:

```bash
iphone-backup --config ~/.config/iphone-backup/config.toml restore \
  --slot A \
  --expected-generation-uuid "<generation-uuid-from-the-listing>" \
  --target-udid "<destination-iphone-udid>" \
  --confirm-target-udid "<destination-iphone-udid>"
```

The target must already be paired and discoverable over Wi-Fi. Cross-device restore compatibility depends on the target iPhone and iOS version.

## Automated tests

GitHub Actions compiles the package and runs the pytest suite on Python 3.12. The suite uses temporary directories, fake devices, fake keyring responses and mocked process/service APIs. It does not emulate real SSD power loss, real device transfer semantics, keychain prompts or a physical restore.

The current test result is recorded in the PR and CI history. Test success is not a substitute for the physical-device acceptance gates in `CLEAN-REBUILD-PLAN.md`.

## Installation and approval boundary

The systemd user units in `systemd/` check for a due backup every five minutes. The scheduler itself enforces the five-day successful-backup interval. The service uses cgroup process cleanup so a stopped service does not leave its backup writer running.

**This branch is not installed or merged.** Existing Backup-A and Backup-B directories have not been changed by this implementation. Installation, real-device backup runs, restore tests and merging remain blocked until the implementation receives fresh independent reviews and the user explicitly approves the next stage.



## Storage estimates, logs and retained audit history

Before and after each run, the runner logs the SSD capacity and free space, the
sizes of Backup-A and Backup-B, the configured reserve, and an estimated space
requirement for the next operation. Before modifying the target slot, it makes
a pre-flight estimate: a full backup uses at least 20 GiB or 1.5 times the
largest existing slot plus 1 GiB; an incremental backup uses at least 1 GiB or
25% of the largest existing slot plus 512 MiB. These are conservative planning
estimates, not guarantees of the iPhone's final backup size. The transfer-time
free-space monitor remains authoritative and stops the writer below the
configured 50 GiB reserve.

The `pymobiledevice3.log` writer log is rotated at 5 MiB, retaining the current
file and one `.1` archive. Settings-audit history is split into durable
32 MiB segments. At most 12 archived segments are retained, and a lookup scans
the latest three archives plus the current log.

Quarantined generations are not automatically deleted by an operator cleanup
job. Before considering cleanup, run `iphone-backup status` and confirm there
is no active transaction, then run `iphone-backup restore` without a slot to
list the independently accepted restore points. Do not remove a quarantine
directory referenced by an active transaction. Review each remaining
`.quarantine/<transaction-id>/` directory individually; preserve a separate
copy if its contents may be needed for investigation. Only after confirming
that at least one accepted backup remains independently restorable should an
operator remove a specific, unreferenced quarantine directory. Never use a
wildcard deletion of the entire `.quarantine` tree.

## Licence

GPL-3.0-or-later. See `LICENSE`, `LICENSING.md` and `LEGAL-NOTICE.md`. The legal notice is informational and is not legal advice.


## Binary rollback boundary

Generation markers written by this version include `payload_audit_ok` in the verification evidence. The previous (merge-base) version's marker reader rejects that key, so it cannot read markers written after the upgrade. If you roll the binary back, restore only from backups in the old backup root — do not point the old binary at the new backup root. Data safety rests on the A/B slot alternation (the other slot's previous backup is always intact) and on any independent pre-upgrade backup, not on binary rollback of the new root.


### Restore safety and locking

The restore listing holds the runner lock while it audits both slots. A scheduled
backup run therefore reports busy while that listing is in progress. Per-slot
restore degradation is limited to expected slot inspection, marker, verification,
storage and filesystem errors; unexpected exceptions abort the listing rather
than being misreported as an unavailable slot. When only one accepted backup
exists, use `--confirm-only-backup` explicitly before restoring it.


### Battery, scheduling and retry safeguards

The systemd timer checks for work every five minutes. A full backup is scheduled at
02:00 local time on its due date (the gate applies to every scheduled backup
attempt, not just full backups). Full A refreshes follow a fixed three-calendar-month
grid anchored to the first Full A; missed dates do not shift the grid. Full B is
due five days after Full A actually completes. Initial bootstrap runs Full A and
Full B immediately on the same day. The full-backup overdue alert has a
fourteen-day grace period after the applicable staggered due date. Before a scheduled full
backup, the runner can issue 6-hour, 3-hour and 15-minute power reminders.

Laptop and iPhone start floors default to 30%; transfer floors default to 20%.
A device connected to power is exempt from its percentage floor. Battery
telemetry is checked before starting and periodically during the transfer. If
either device drops below its transfer floor, the writer is stopped and the
candidate remains work in progress.

An unfinished attempt is tracked separately from accepted-backup history. The
default attempt deadline is 48 hours, with repeat warnings no more than once
every 24 hours. Retry delays start at 60 seconds, double after each unsuccessful
or postponed attempt, and cap at one hour. Ten consecutive unsuccessful or
postponed attempts trigger a repeated-failure alert. A successful transaction
commit clears the attempt counters and retry deadline.

Alert delivery quotas are stored per alert type and per channel in
`alert-quota.json`; a failed channel can be retried without resending to a
channel that succeeded. Fallback-warning alerts intentionally bypass the shared
daily quota. The runner appends the `pymobiledevice3` stdout/stderr stream to
`pymobiledevice3.log` in the state directory. A separate alert is raised when
no successful verified backup has been recorded for more than ten days.
