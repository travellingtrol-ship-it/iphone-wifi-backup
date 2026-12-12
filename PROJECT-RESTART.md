# iPhone Wi-Fi Backup — project restart notes

**Last updated:** 12 December 2026  
**Current candidate:** 0.2.0-rc4 (review branch; not merged or installed)  
**Status:** 47 automated tests pass; independent peer review and real-device validation remain pending.

## 1. Repositories

- GitHub: https://github.com/travellingtrol-ship-it/iphone-wifi-backup
- Codeberg: https://codeberg.org/j5701sv8j_mozmail/iphone-wifi-backup-linux

The public `main` branches currently contain 0.2.0-rc3. The rc4 fixes are on GitHub branch:

`fix/rc4-safe-recovery`

Current branch HEAD: `d4e33620527bd579b2eadd15148cf49b1b584606`

Draft peer-review pull request: https://github.com/travellingtrol-ship-it/iphone-wifi-backup/pull/1

The latest rc4 work is not yet merged into GitHub main or synchronised to Codeberg. Keep the two hosts aligned after review.

## 2. Current rc4 changes

- Full-swap recovery no longer deletes an installed candidate merely because verification raised an exception. When verification is ambiguous and a previous generation exists, both directories are preserved and the runner stops for manual resolution.
- If the staged-generation rename fails, rollback is attempted. If rollback also fails, a critical error is logged and the previous and staging directories are preserved.
- Keyring lookup command is constructed dynamically at verification time.
- Transaction path construction validates that the slot is A or B.
- Regression tests cover the above cases and the non-dry-run 50–100 GiB warning band.
- GitHub Actions compiles the Python files and runs the unit tests.

**Automated result:** 47 tests passed; Python compilation passed. CI run:
https://github.com/travellingtrol-ship-it/iphone-wifi-backup/actions/runs/49020980779

## 3. Important remaining limitations

1. Verification checks metadata, encryption flag, password access and the decrypted manifest. It does not decrypt/checksum every payload file.
2. Incremental backups update the chosen generation in place. A failed transfer can partially update that generation; the other A/B generation is left untouched.
3. The simulated end-to-end test mocks verification. No physical iPhone backup/restore test has been performed by rc4 CI.
4. Real Wi-Fi interruption/resume, keyring availability under systemd, and unattended operation remain untested.
5. Email/iPhone alerts, the >10-day full-backup warning and the dated settings-change log are not implemented.
6. A real restore has not been tested.

## 4. Agreed backup design and user requirements

- Laptop: Lenovo ThinkPad X1 Extreme Gen 3, model 20TK000AMB.
- OS: Ubuntu 26.04.1 LTS.
- iPhone: iPhone 17, iOS 27.2.1.
- Backup destination: dedicated 2 TB Samsung SSD.
- Two independent generations: Backup-A and Backup-B.
- Ordinary backups every five days, incremental.
- Full A refresh every three months; full B refresh five days after A.
- Storage policy: under 100 GiB free, alert once per day; 50–100 GiB permits backup with warning; below 50 GiB postpones/stops backup.
- If the phone is unavailable, retry on a later timer tick; the five-day interval starts after successful verification.
- Encrypted local backups; no iCloud.
- Do not install or enable automation until peer review is complete and the user explicitly approves.

### Existing backup baseline

- Backup-A contains the original USB-created backup from 9 December 2026. The planned first Wi-Fi replacement of A was a full backup on its turn.
- Backup-B contains the first Wi-Fi backup made 10 December 2026; offline manifest/decryption verification passed.
- The initial B verification was successful. The runner's `--initialize` operation expects Backup-B to be present and verifiable.

### Local setup details (keep private)

The real device UDID, SSD mount UUID/path, IP address, keyring password and private `backup.env` belong only in the user's local configuration. They are intentionally not repeated in this public project note. Do not commit `backup.env`, backup folders, logs containing device identifiers, or keyring data.

## 5. Tomorrow's starting point

First inspect the local clones and branch status. The known local paths are:

- Existing Codeberg sync clone: `/home/joe/Desktop/iPhone programming/iphone-backup-codeberg-sync`
- Earlier extracted project folder: `/home/joe/Desktop/iPhone programming/iphone-backup-public-review`

The sync clone was originally cloned from GitHub main and has Codeberg as a remote. It may still be on main at rc3. Fetch the rc4 branch from GitHub before using it.

Suggested first command in a terminal:

```bash
cd "/home/joe/Desktop/iPhone programming/iphone-backup-codeberg-sync" && git status --short --branch && git remote -v
```

Then fetch the rc4 branch:

```bash
git fetch origin fix/rc4-safe-recovery
```

Inspect the candidate:

```bash
git switch --create fix/rc4-safe-recovery --track origin/fix/rc4-safe-recovery
python3 -m py_compile iphone-backup.py test_iphone_backup.py
python3 -m unittest -v
```

If the local branch already exists, switch to it and pull instead of creating it again.

## 6. Next project tasks, in order

1. Inspect the rc4 branch and compare it with Gemini's findings.
2. Ask Gemini to review the rc4 text bundle; focus on the recovery changes and the new tests.
3. Obtain another independent peer review.
4. Review the manifest/payload format and determine whether safe payload-level integrity checking can be implemented with the actual pyiosbackup format.
5. Decide how to mitigate partial in-place incremental updates without doubling storage requirements or risking the alternate generation.
6. Synchronise the reviewed rc4 branch to Codeberg; preserve commit history.
7. Only after peer review, discuss physical-device tests. Installation/automation still requires the user's explicit approval.

## 7. Project operating rules

- One command per turn; wait for its output before the next command.
- Never invent or assume the user's email address or Git identity. Never configure Git identity without explicit user approval.
- Do not install or enable the backup service without explicit approval.
- Do not change the existing backups or run a real restore as part of software review.
- Keep secrets, identifiers and private paths out of public commits.
- Distinguish tests that passed in simulation/CI from tests performed on the actual iPhone.
- Do not claim payload integrity, unattended operation or restore capability until directly tested.
- No iCloud.

## 8. Project files

Main files:
- `iphone-backup.py` — scheduler, storage policy, backup runner, verification and transaction recovery.
- `test_iphone_backup.py` — unit and simulation tests.
- `iphone-backup.service`, `iphone-backup.timer` — systemd user units.
- `iphone-backup-launcher.sh` — environment/virtualenv launcher.
- `backup.env.example` — placeholders for private local configuration.
- `README.md`, `REVIEW-REPORT.md`, `TEST-RESULTS.txt` — user/developer documentation and test status.
- `SECURITY.md`, `LEGAL-NOTICE.md`, `LICENSING.md`, `UPSTREAM-REFERENCES.md`, `CONTRIBUTING.md`, `LICENSE` — security, legal and licensing documents.
- `.github/workflows/tests.yml` — automated compile and unit-test workflow.
