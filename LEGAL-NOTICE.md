# Legal and regulatory information

**Status:** Informational project notes for the 0.2.0-rc3 peer-review candidate. This document is not legal advice, a legal opinion, an export-control classification, or a guarantee of compliance in every jurisdiction.

## Project and distribution model

This repository publishes source code under GPL-3.0-or-later for public inspection and peer review. The project is currently presented as a free, non-commercial community software project. There is no paid service, advertising, data brokerage, hosted backup service, or collection of user data as part of the software described here.

That description is a statement of the current project model, not a permanent legal exemption. If the software is monetised, supplied as part of a paid product or service, or supported by a legal entity in a sustained commercial context, the applicable regulatory analysis must be revisited.

## European Union

### Cyber Resilience Act

Regulation (EU) 2024/2847 (the Cyber Resilience Act, or CRA) gives free and open-source software special treatment. The European Commission explains that FOSS made available outside a commercial activity is generally outside the CRA's product-on-the-market scope. The CRA also creates a distinct regime for certain **legal persons** acting as open-source software stewards: entities that systematically provide sustained support for FOSS intended for commercial activities and ensure its viability.

A public source-code repository or an individual contribution does not, by itself, establish that the contributor is such a steward. The project's present non-commercial status is relevant, but the facts must be reassessed if its operating model changes. This repository does not claim CRA conformity, CE marking, or manufacturer status.

### Product Liability Directive

Article 2(2) of Directive (EU) 2024/2853 excludes free and open-source software developed or supplied outside the course of a commercial activity from that Directive. The Directive does not displace other legal regimes, including data-protection law or national contractual and non-contractual liability rules. The exclusion depends on the actual circumstances; it is not a blanket immunity.

### Data protection and privacy

The published source and example configuration are intended to contain placeholders, not real device identifiers, IP addresses, backup paths, credentials, backup contents or personal logs. The program is designed to operate on local storage and does not provide a cloud backup service.

This does not make the GDPR inapplicable to every person who uses, develops or distributes the project. Anyone processing personal data in a role and context covered by the GDPR remains responsible for their own obligations. Public issue reports should be minimised and sanitised.

## United States

### Copyright and AI-assisted development

Copyright protection depends on applicable law and the human-authorship requirements of the relevant jurisdiction. The US Copyright Office's January 2025 report explains that AI assistance does not automatically prevent copyright protection, but purely AI-generated material is not protected merely because a person supplied prompts. Human-authored expression, including sufficiently original selection, arrangement, editing and modifications, may be protected.

This repository therefore does not assert that a single person or an undefined group owns every line. Copyright in copyrightable human contributions remains with the relevant author or rights holder. See [LICENSING.md](LICENSING.md). The GPL grant applies only to material for which the relevant rights holder has authority to grant it.

### Encryption export controls

The runner does not implement its own encryption algorithm or cryptographic protocol. It invokes separately installed tools, including `pymobiledevice3`, to create encrypted device backups and uses `pyiosbackup` to read and verify the encrypted backup manifest.

This technical description is not an export classification. Under the US Export Administration Regulations, treatment of publicly available encryption source code depends on the applicable classification and conditions. The special notification in 15 CFR § 742.15(b)(2) concerns qualifying 5D002 source code that provides or performs non-standard cryptography. BIS also explains that a new program does not automatically become exempt merely because it incorporates or calls publicly available open-source code; the new item may need to be evaluated as a whole.

No ECCN, mass-market classification, CCATS determination, or export-control opinion has been obtained for this project. Anyone exporting, re-exporting, or commercially distributing it should assess the complete software and applicable facts with a qualified export-control professional.

## Third-party software and trademarks

The project invokes separately installed dependencies; it does not bundle their code or binaries in this repository. Each dependency remains subject to its own licence. See [UPSTREAM-REFERENCES.md](UPSTREAM-REFERENCES.md).

Apple, iPhone and related marks belong to their respective owners. This is an independent community project and is not affiliated with, endorsed by, or sponsored by Apple Inc.

## No warranty

The software is a peer-review candidate. It has not been validated as production-ready on all supported systems or devices, and a real restore has not been tested. The GPL licence and its warranty disclaimer in [LICENSE](LICENSE) apply. This document does not add a warranty or limit rights that cannot lawfully be excluded.
