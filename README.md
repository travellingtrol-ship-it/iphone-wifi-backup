# Encrypted iPhone Wi-Fi Backup for Linux — Clean Rebuild

**Status:** implementation and automated-test phase; draft pull request, not approved for installation.  
**Platform target:** Ubuntu 26.04, Python 3.12, systemd user services.  
**Backup engine:** `pymobiledevice3` MobileBackup2 with `pyiosbackup` encrypted-manifest verification.

This branch is a clean implementation in `src/iphone_backup/`. It does not use the previous runner as its implementation foundation.

## Intended backup policy

- Two independently identifiable generations: `Backup-A/<UDID>` and `Backup-B/<UDID>`.
- One successful backup every five days; the next interval starts only after a committed, verified backup.
- Alternate A/B generations.
- Quarterly full refresh of A, followed five days later by a full refresh of B. Because the latest successful slot is protected, a due refresh may wait for that slot to become inactive; the observed A/B full-refresh interval can therefore drift to roughly 90–101 days.
- Ordinary incremental backups update the older A/B slot in place. The most recently successful slot is verified and remains untouched as the protected recovery generation.
- Each target slot is durably marked as updating and is unavailable for restore until verification and commit finish. An interrupted or uncertain target is rebuilt with a full backup; the protected slot remains unchanged.
- The incremental path does not copy, clone, or hash the full generation. It writes the changed backup data and metadata produced by MobileBackup2, plus bounded journal and marker records. For a 300 GiB generation, the planned eight staggered A/B quarterly full refreshes are about 2.4 TiB/year of intentional full-backup writes; the avoidable extra 300 GiB copy on each five-day incremental (about 21.4 TiB/year) is eliminated. Actual changed data and exceptional full rebuilds remain additional write costs.
- A missed device window leaves the selected slot pending; the 15-minute systemd timer retries Bonjour discovery. Repeated writer or verification failures use jittered exponential backoff from 15 minutes up to 6 hours; device absence and low-space preflight postponements do not consume failure attempts.
- Below 100 GiB free, send one daily storage warning through both configured channels. Below 50 GiB, postpone or stop the transfer. Before a full refresh, require estimated backup size plus a safety margin and the 50 GiB reserve.
- Warn once daily when more than ten days have elapsed since the last successful backup, whether incremental or full. Any successful verified backup resets this timer. Separately, send a non-daily reminder at most once every 30 days if either slot's quarterly full refresh is more than 101 days overdue. Storage, backup-age and operational warnings have independent daily delivery slots per channel.
- Keep a dated, hash-only log of identifiable preference/configuration artifact changes. A committed generation's audit identity is persisted with the commit. The audit is supplemental: if an allowlisted artifact cannot be read or an earlier audit remains pending, an explicit incomplete-audit event is recorded and later backups continue. Audit history rotates into bounded, durable segments.
- No iCloud dependency.

## Implementation components

The package is split by responsibility:

- `config.py` — strict TOML configuration and path validation.
- `device_discovery.py` — paired-UDID Bonjour discovery.
- `backup_tool.py` — monitored `pymobiledevice3` subprocess, bounded shutdown escalation, free-space checks and private diagnostic output logs. Logs are capped at 5 MiB each with ten-run retention under the internal state directory. Storage notifications are deferred until the writer exits, so SMTP/HTTP delays cannot block the 30-second storage monitor.
- `inplace.py` — durable in-place transaction journal, protected A/B anchor, recovery and update markers.
- `verification.py` — encrypted-manifest decryption into an in-memory SQLite database, with deterministic connection cleanup and device-identity checks.
- `generation.py`, `durability.py`, `storage.py` — generation markers, filesystem identity and durability barriers.
- `transaction.py` — journalled PREPARING, candidate registration, promotion, rollback, retirement, recovery and phase-aware operator resolution.
- `scheduler.py`, `monitor.py`, `alerts.py`, `notifications.py` — cadence, thresholds, per-alert-class daily throttles, email and authenticated ntfy push.
- `settings_inventory.py`, `settings_audit.py` — hashes of selected settings artifacts; preference values are not stored.
- `restore.py` — explicit-confirmation restore through the pymobiledevice3 Python API, retrieving the encryption password from Secret Service rather than process arguments.
- `runner.py`, `cli.py` — orchestration and command-line interface.

## Verification levels and limitations

A successful automated verification means that the backup is encrypted, Info.plist and Status.plist identify the expected source iPhone and a finished snapshot, the encrypted manifest can be decrypted and enumerated, and every manifest-listed payload path exists as a safe regular file with the expected encrypted size. Payload contents are not individually decrypted and compared with plaintext hashes, and no physical restore has yet been performed.

Generation markers retain payload-audit and filesystem-durability evidence. During an incremental update, the older slot is marked unavailable and modified in place; the latest successful slot remains the protected recovery generation. The new marker and scheduler state are committed only after payload audit and the filesystem durability barrier.

The settings audit records file-level additions, removals and content-hash changes under selected HomeDomain, RootDomain and AppDomain preference/configuration paths. It is not a universal iOS settings history and does not record preference values.

The restore command checks the source generation and durability marker, then copies the backup to a private temporary directory on the internal disk. It verifies that private snapshot and restores from its read-only copy, so later changes to the external generation cannot alter the data being restored. This requires enough free space on the internal disk for a complete temporary copy; restore stops safely if that space is unavailable. The destination UDID must be repeated as confirmation. **No physical restore has yet been performed.**

## Pinned dependencies

The complete runtime dependency closure is pinned in `requirements-runtime.lock`. Install that lock first, then install this package without a second dependency-resolution pass:

```bash
python -m pip install -r requirements-runtime.lock
python -m pip install --no-deps -e .
```

Development and CI also install `requirements-test.lock`; it contains only the pinned test runner and its test-only dependencies.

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
history. It refuses to archive an unrecognized or corrupt journal. This option is only for a
confirmed-stopped legacy runner; it does not stop the old systemd service for you.

Initialization requires an explicit confirmation that the legacy writer has stopped. It validates the SSD identity, checks the A/B directory layout, decrypts and verifies any existing A/B generations, adds generation/durability markers, and creates the internal journal with a full A backup pending immediately. It does not replace or delete backup payload data. If initialization is interrupted, rerunning it revalidates the existing generations and completes the journal bootstrap.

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
  --target-udid "<destination-iphone-udid>" \
  --confirm-target-udid "<destination-iphone-udid>"
```

The target must already be paired and discoverable over Wi-Fi. Cross-device restore compatibility depends on the target iPhone and iOS version.

## Automated tests

GitHub Actions compiles the package and runs the pytest suite on Python 3.12. The suite uses temporary directories, fake devices, fake keyring responses and mocked process/service APIs. It does not emulate real SSD power loss, real device transfer semantics, keychain prompts or a physical restore.

The current test result is recorded in the PR and CI history. Test success is not a substitute for the physical-device acceptance gates in `CLEAN-REBUILD-PLAN.md`.

## Installation and approval boundary

The systemd user units in `systemd/` check for a due backup every 15 minutes. The scheduler itself enforces the five-day successful-backup interval. The service uses cgroup process cleanup so a stopped service does not leave its backup writer running.

**This branch is not installed or merged.** Existing Backup-A and Backup-B directories have not been changed by this implementation. Installation, real-device backup runs, restore tests and merging remain blocked until the implementation receives fresh independent reviews and the user explicitly approves the next stage.

## Licence

GPL-3.0-or-later. See `LICENSE`, `LICENSING.md` and `LEGAL-NOTICE.md`. The legal notice is informational and is not legal advice.
