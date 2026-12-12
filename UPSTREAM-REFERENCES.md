# Upstream references checked for this release candidate

## Runtime dependencies

- [`pymobiledevice3`](https://github.com/doronz88/pymobiledevice3) and its [`backup2` command reference](https://doronz88.github.io/pymobiledevice3/cli/backup2/).
  - Upstream project states GPL-3.0-or-later.
  - Backup destination is a parent directory with a per-device UDID subdirectory.
  - Incremental is the default when valid metadata exists; empty or incomplete destinations are promoted to full backups.
  - `--full`, `--mobdev2`, and `--mobdev2-host` are documented options.
- [`pyiosbackup`](https://pypi.org/project/pyiosbackup/).
  - Documents `Backup.from_path(path, password)` and `iter_files()`.
  - Package metadata lists GPL-3.0-or-later.
- [`systemd.timer`](https://www.freedesktop.org/software/systemd/man/latest/systemd.timer.html) reference documents calendar timers and `Persistent=true` catch-up behavior.

## Legal and regulatory primary sources

- EU Cyber Resilience Act, Regulation (EU) 2024/2847: [EUR-Lex consolidated text](https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX:32024R2847) and [European Commission open-source guidance](https://digital-strategy.ec.europa.eu/en/policies/cra-open-source).
- EU Product Liability Directive (EU) 2024/2853: [EUR-Lex](https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX:32024L2853).
- US Bureau of Industry and Security, encryption controls: [15 CFR § 742.15](https://www.bis.gov/regulations/ear/742) and [BIS guidance on encryption items not subject to the EAR](https://www.bis.gov/learn-support/encryption-controls/encryption-items-not-subject-to-ear).
- US Copyright Office, [Copyright and Artificial Intelligence, Part 2 — Copyrightability](https://www.copyright.gov/ai/Copyright-and-Artificial-Intelligence-Part-2-Copyrightability-Report.pdf).

The `pymobiledevice3` command reference was cross-checked against the runner's command construction. The systemd calendar expression in the timer template was separately parsed with `systemd-analyze calendar`. The legal references are included for transparency and do not constitute a formal legal opinion or a product classification.
