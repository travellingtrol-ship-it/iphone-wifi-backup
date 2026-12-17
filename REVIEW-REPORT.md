# Technical review report — 0.2.0-rc3

Updated: 12 December 2026

## Technical review baseline

The 0.2.0-rc2 candidate was tested in an isolated environment:
- 44 automated tests passed.
- Python syntax compilation passed.
- systemd calendar expression parsed with `systemd-analyze calendar`.
- systemd unit syntax checked with a placeholder executable.
- Tests used simulated CLI and filesystem operations; no physical iPhone, keyring or SSD was used.

The 0.2.0-rc3 changes in this commit are legal, attribution and documentation changes. The test results above refer to rc2's technical code, not a newly executed rc3 test run.

## Technical limitations

- The verifier decrypts and enumerates the manifest; it does not independently decrypt every payload.
- The timer calendar expression was parsed successfully. Actual `%h` paths and user-session behaviour have not been validated on the target ThinkPad.
- Wi-Fi discovery, keyring availability under systemd, retry behaviour, and restore remain to be tested on a physical iPhone.
- Email/iPhone notifications and the dated settings-change log remain planned features, not implemented functionality.

## Legal review changes in rc3

1. Removed blanket copyright assertions naming an undefined group of "contributors" from the Python runner and shell launcher.
2. Clarified that copyright remains with the relevant rights holders and that the repository does not assert ownership of all AI-assisted or contributed material.
3. Clarified the GPL-3.0-or-later grant and contributor authority without requesting a copyright assignment.
4. Added legal and regulatory notes covering the EU Cyber Resilience Act, Product Liability Directive, GDPR context, US copyright authorship principles and US encryption export-control issues.
5. Added primary-source references and corrected dependency attribution for `pymobiledevice3`.
6. Clarified that the software invokes separately installed cryptographic/backup tools and that no export classification or formal legal opinion has been obtained.

## Legal status and limits

This is a documentation-level risk reduction, not a legal certification. The actual rights in each copyrightable contribution and the complete export-control classification of the software have not been independently established. The legal note must be revisited if the project becomes monetised, is supplied commercially, or is maintained by a legal entity in a sustained commercial context.

See [LEGAL-NOTICE.md](LEGAL-NOTICE.md), [LICENSING.md](LICENSING.md) and [UPSTREAM-REFERENCES.md](UPSTREAM-REFERENCES.md).
