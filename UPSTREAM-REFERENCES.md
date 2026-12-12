# Upstream references checked for this release candidate

- `pymobiledevice3 backup2` command reference: https://doronz88.github.io/pymobiledevice3/cli/backup2/
  - Backup destination is a parent directory with a per-device UDID subdirectory.
  - Incremental is the default when valid metadata exists; empty or incomplete destinations are promoted to full backups.
  - `--full`, `--mobdev2`, and `--mobdev2-host` are documented options.
- `pyiosbackup` package and Python API: https://pypi.org/project/pyiosbackup/
  - Documents `Backup.from_path(path, password)` and `iter_files()`.
  - Package metadata lists GPL-3.0-or-later.
- systemd timer reference: https://www.freedesktop.org/software/systemd/man/latest/systemd.timer.html
  - Documents calendar timers and `Persistent=true` catch-up behavior.
- GitHub secret scanning and push protection: https://docs.github.com/en/code-security/how-tos/secret-protection/secret-scanning/enabling-secret-scanning-features
- Codeberg first repository and contribution workflow: https://docs.codeberg.org/getting-started/first-repository/

The command reference was cross-checked against the runner's command construction. The systemd calendar expression in the timer template was separately parsed with `systemd-analyze calendar`.
