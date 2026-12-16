# Encrypted iPhone Wi-Fi Backup Runner

**Version:** 0.2.0-rc12 — peer-review candidate  
**Platform:** Linux (tested in an isolated Python simulation; real-device automation still requires validation)

A small Python runner for maintaining two independent encrypted iPhone backup generations (`Backup-A` and `Backup-B`) over Wi-Fi using `pymobiledevice3`.

## What it does

- Alternates between A and B on a five-day interval measured from the last successful, verified backup.
- Uses incremental backups for ordinary runs.
- Performs a quarterly full refresh of A, then B five days later.
- Writes full backups into a staging directory and only replaces the previous generation after offline verification succeeds.
- Recovers interrupted full-generation swaps using a durable transaction ID and persistent UUID markers; a restored old generation is never credited as a completed full refresh.
- Synchronises backup-root directory entries after generation renames/deletions and records scheduler completion before clearing the transaction journal.
- Existing generation markers are directory-synced again on every read before their UUID can be committed to a transaction journal.
- Operator acceptance preserves the original backup completion timestamp.
- Recovery inspection reports whether a usable previous-generation rollback is actually available and displays a transaction ID; explicit resolutions require that exact ID, verify the mounted SSD store, and preserve rejected candidates.
- Dry runs leave pending recovery journals and generation directories untouched; recovery commands return a distinct non-zero status when skipped by lock contention.
- Stops a backup if free disk space drops below 50 GiB; logs a warning below 100 GiB.
- Uses GNOME Keyring / Secret Service to retrieve the backup password for manifest verification. The password is not placed in command-line arguments.
- Uses an exclusive lock, atomic state-file replacement, restricted state-directory permissions, a rotating log and an eight-hour timeout.
- Uses Bonjour mobdev2 discovery by default; an explicit host can be configured.

## Licence and authorship

The project files are offered under the GNU General Public License, version 3 or (at your option) any later version. The complete licence text is in [`LICENSE`](LICENSE). SPDX identifier: `GPL-3.0-or-later`.

Copyright remains with the respective rights holders. The repository does not claim that one person or an undefined group owns every file or contribution. Some development used AI assistance; no copyright is claimed in material that is not copyrightable under applicable law. See [`LICENSING.md`](LICENSING.md) for the authorship and contribution terms.

## Legal and regulatory information

This is a free, non-commercial peer-review project at present. The EU Cyber Resilience Act and Product Liability Directive contain specific provisions for free and open-source software supplied outside commercial activity; their application depends on the actual facts and does not create blanket immunity. The GDPR and other applicable laws remain relevant where their conditions are met.

The runner does not implement its own encryption algorithm. It invokes separately installed backup and verification tools. No US export-control classification or legal opinion has been obtained. See [`LEGAL-NOTICE.md`](LEGAL-NOTICE.md) for the project's legal scope, relevant primary sources and limitations. This notice is informational, not legal advice.

## Current review status

- RC7: 73 automated tests passed on GitHub Actions (Python 3.12); Python syntax compilation passed. CI run: https://github.com/travellingtrol-ship-it/iphone-wifi-backup/actions/runs/49562021397
- Regression tests cover transaction identity, rollback detection, stale resolution IDs, failed staging acceptance, scheduler reconciliation, directory synchronisation, dry-run preservation, mounted-store checks and lock contention.
- Tests use temporary directories and mocks; they do not prove physical SSD power-loss durability or unattended operation on a physical iPhone.
- A real restore has not been tested.
- The manifest verifier decrypts and enumerates the backup manifest. It does not decrypt every payload file. Incremental runs update their selected generation in place; a failed transfer may leave that generation partially updated, while the other A/B generation remains untouched.

This release is a peer-review candidate, not a claim of production readiness or legal certification.

## RC6/RC7 version transition

Before switching from RC6 to RC7, stop the timer and confirm neither slot has a pending full-transaction journal or staging/previous directory. If a schema-1 RC5 journal exists, use RC5 to inspect and resolve it; if a schema-2 RC6 journal exists, use RC6, then confirm both slots are clear before starting RC7. RC7 can inspect RC5 schema-1 and RC6 schema-2 legacy journals but refuses to reinterpret them. A legacy journal on either slot blocks all RC7 backup activity, including dry runs, until the matching older release resolves it. Do not downgrade to RC6 while any schema-3 RC7 journal exists; first complete or resolve the transaction with RC7.

## Requirements

- Linux with Python 3.10 or later.
- `pymobiledevice3` installed in a dedicated virtual environment.
- `pyiosbackup` installed in the same environment (used for encrypted manifest verification).
- `libsecret-tools` / `secret-tool` and an unlocked Secret Service keyring.
- `systemd` user services for periodic execution.
- An iPhone already paired with the computer, Wi-Fi backup connectivity enabled, and encrypted backups enabled on the device.

The script does not use iCloud.

## Configuration

Copy `backup.env.example` to `~/.config/iphone-backup/backup.env`, edit the values for your machine, and set permissions to `0600`. The file contains device identifiers and local paths and must remain private.

The launcher uses `IPHONE_BACKUP_PYTHON` to run the script inside the same virtual environment that contains `pyiosbackup`. The environment variables configure:

| Variable | Purpose |
|---|---|
| `IPHONE_BACKUP_MOUNT` | Mount point of the dedicated backup SSD |
| `IPHONE_BACKUP_ROOT` | Parent directory containing `Backup-A` and `Backup-B` |
| `IPHONE_BACKUP_UDID` | iPhone UDID |
| `IPHONE_BACKUP_TIMEZONE` | IANA time zone used for scheduling |
| `IPHONE_BACKUP_VENV` | Virtual-environment path |
| `IPHONE_BACKUP_PMD` | Optional explicit `pymobiledevice3` executable path |
| `IPHONE_BACKUP_MOBDEV2_HOST` | Optional fixed IP/hostname; blank uses Bonjour discovery |
| `IPHONE_BACKUP_KEYRING_SERVICE` | Secret Service lookup attribute (default `iphone-backup`) |
| `IPHONE_BACKUP_STATE_DIR` | Optional state/log directory override |
| `IPHONE_BACKUP_BASELINE_*` | Initial successful-backup history used by the one-time `--initialize` operation |

`backup.env.example` contains placeholders only. Do not commit the real `backup.env` file.

The first initialization requires both generation directories to exist and Backup-B to contain a valid encrypted backup. `--initialize` checks the mounted storage and verifies Backup-B before creating the state file. It refuses to overwrite an existing state file.

## Installing the files (after review)

Create the user directories and install the runner, launcher and unit templates:

```bash
mkdir -p ~/bin ~/.config/iphone-backup ~/.config/systemd/user
install -m 700 iphone-backup.py ~/bin/iphone-backup.py
install -m 700 iphone-backup-launcher.sh ~/bin/iphone-backup-launcher.sh
install -m 600 backup.env.example ~/.config/iphone-backup/backup.env
install -m 600 iphone-backup.service ~/.config/systemd/user/
install -m 600 iphone-backup.timer ~/.config/systemd/user/
```

Edit `~/.config/iphone-backup/backup.env` with the correct mount point, UDID, virtual-environment Python path and bootstrap dates. Create the A/B folders and confirm the existing Backup-B generation verifies. Store the encrypted backup password in GNOME Keyring under the configured service and `device` attribute.

After the private environment file and existing generations are ready, source the file in a terminal and initialize once. Then run a dry-run and inspect the log before enabling the timer:

```bash
set -a
. "$HOME/.config/iphone-backup/backup.env"
set +a
"$IPHONE_BACKUP_PYTHON" "$HOME/bin/iphone-backup.py" --initialize
"$IPHONE_BACKUP_PYTHON" "$HOME/bin/iphone-backup.py" --dry-run
systemd-analyze --user verify ~/.config/systemd/user/iphone-backup.service ~/.config/systemd/user/iphone-backup.timer
systemctl --user daemon-reload
systemctl --user enable --now iphone-backup.timer
```

Inspect scheduling and logs with:

```bash
systemctl --user list-timers iphone-backup.timer
journalctl --user -u iphone-backup.service
```

The timer is not intended to wake a powered-off computer. It catches up a missed calendar activation when the user service manager is running again. The Secret Service keyring must be unlocked when the backup runs.

## Running the tests

Place `iphone-backup.py` beside `test_iphone_backup.py`, then run:

```bash
python3 -m py_compile iphone-backup.py test_iphone_backup.py
python3 -m unittest -v
```

The tests do not need an iPhone, keyring password, or mounted backup disk.

## Manual operation

After creating the private environment file and preparing both backup generations:

```bash
set -a
. "$HOME/.config/iphone-backup/backup.env"
set +a
"$IPHONE_BACKUP_PYTHON" "$HOME/bin/iphone-backup.py" --initialize
"$IPHONE_BACKUP_PYTHON" "$HOME/bin/iphone-backup.py" --dry-run
```

A normal invocation performs at most one due backup:

```bash
"$IPHONE_BACKUP_PYTHON" "$HOME/bin/iphone-backup.py"
```

### Full-backup recovery

Inspect a held transaction first:

```bash
"$IPHONE_BACKUP_PYTHON" "$HOME/bin/iphone-backup.py" --show-full-recovery A
```

The JSON output includes a `recovery_id`. Supply that exact ID when resolving the inspected hold:

```bash
"$IPHONE_BACKUP_PYTHON" "$HOME/bin/iphone-backup.py" \
  --resolve-full-recovery A --resolution restore_previous \
  --recovery-id "<recovery_id>"
```

Supported resolutions are `restore_previous`, `accept_staging`, and `accept_installed`. If an invalid installed target is present, `restore_previous` preserves it under a transaction-specific rejected name before restoring the previous generation. Operator acceptance of an installed full generation updates the scheduler; restoring the previous generation does not. A recovery command skipped because another process holds the lock exits with status 75.

## systemd user scheduling

Review `iphone-backup.service` and `iphone-backup.timer` in the repository root. The timer runs a check every 15 minutes; the script itself decides whether a five-day backup is due. A failed or unavailable-device run does not advance the state, so a later timer tick retries the same slot. The keyring must be available to the user service session.

## Agreed storage policy

- At least 100 GiB free: normal operation.
- 50–100 GiB free: backup proceeds and a warning is logged.
- Below 50 GiB free: backup is postponed or stopped.
- Full staging also requires free space at least equal to the existing generation's size plus the 50 GiB reserve.

## Known limitations / roadmap

The following features are not in this runner yet:

1. Once-daily email and iPhone alerts for low storage.
2. Once-daily warning when no successful full backup has occurred for more than ten days.
3. A dated settings/configuration-change log derived from selected backup artifacts.
4. A tested restore workflow to this or another iPhone.
5. A physical-device test of unattended Wi-Fi discovery and interrupted-transfer retry/resume.

These are tracked separately so the project does not claim functionality that has not been implemented or verified.

## Privacy and support requests

Do not attach backup directories, `backup.env`, keyring exports, device UDIDs, serial numbers, IP addresses, or logs containing personal device information to public issues. Report the software version, sanitised error message, Linux/Python versions, and a minimal reproduction instead.

See [`SECURITY.md`](SECURITY.md) and [`CONTRIBUTING.md`](CONTRIBUTING.md) before opening an issue.


## RC9 review corrections

RC9 separates generation-marker parsing from directory fsync errors, keeps recovery inspection available when a generation marker is malformed, and reports rollback availability only when the resolver can validate the recorded previous generation and any staged candidate. Staged acceptance verifies that the staging UUID still matches the transaction journal before it can be installed. Initial scheduler baselines and timezone configuration are read at runtime rather than being frozen at module import.

The verifier still checks encrypted manifest readability, not every payload object's presence, contents or decryptability. Incremental transfers still update the selected generation in place; an interrupted incremental run can leave that slot partially updated. These remain explicit limitations pending a safer incremental design and real restore testing.


## RC10 review corrections (2026-12-15)

- Recovery inspection now reads generation markers without creating them; missing/malformed markers make eligibility unavailable, while filesystem I/O errors remain distinguishable and propagate.
- Rollback availability is limited to schema-3 manual-recovery holds and requires the same previous/staging layout the resolver can act on; an already-restored target is considered only when the previous path is absent.
- Recovery validates the configured timezone before any mutating resolution, preventing accept-staging from renaming a candidate before timestamp creation fails.
- Regression tests cover read-only inspection, manual-hold/layout eligibility, and invalid-timezone preflight.

RC10 is a review candidate only. CI and independent review status are tracked in its pull request. Existing limitations remain: incremental backups modify the selected generation in place; verification does not audit every payload; physical-device, unattended, interruption/resume, and restore tests remain outstanding.


## RC11 review corrections

RC11 corrects the RC10 test decorator placement and strengthens the timezone regression assertion so it checks the exact configuration error before verification. Recovery inspection retains its transaction ID when a target marker read fails, reports the affected check as indeterminate, and continues independent previous-generation eligibility checks. Timezone preflight is required only when an acceptance path needs to generate a new completion timestamp; rollback remains timezone-independent. RC10's CI failure and RC11's own pending validation are documented separately.


## RC12 review corrections

RC12 addresses the independent RC11 review findings: accurate release version reporting; timezone-independent validation of stored offset-aware timestamps; mandatory staged-generation identity for installed acceptance; identity checks before deleting recovery candidates; scheduler state is saved before retiring the rollback copy; retryable rollback cleanup and pre-install interruption recovery; mutually exclusive recovery CLI modes; and least-privilege CI permissions with reduced duplicate workflow triggers. A missing original completion timestamp is explicitly replaced with the acceptance time, which becomes the scheduler baseline. RC12 passed Python 3.12 syntax compilation and all 85 automated unit tests on commit 063f19577f3cfb39119987259ddcd27e03f77b0d (GitHub Actions run 49745733114). Independent review is still pending.
