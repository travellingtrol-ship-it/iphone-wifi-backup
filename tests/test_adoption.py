from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from uuid import uuid4

import pytest

from iphone_backup.adoption import AdoptionError, LegacyGenerationAdopter
from iphone_backup.generation import GenerationMarker, read_marker, write_marker
from iphone_backup.models import DurabilityEvidence, Slot, VerificationEvidence, VerificationLevel


class FakeGuard:
    def validate(self):
        return "ext4"


def evidence(count=2):
    return VerificationEvidence(
        level=VerificationLevel.PAYLOAD_AUDIT,
        verified_at=datetime.now(timezone.utc),
        file_count=count,
        manifest_ok=True,
    )


def legacy_backup(root: Path, device_udid: str = "device-1") -> Path:
    path = root / "A" / "Backup" / device_udid
    path.mkdir(parents=True)
    manifest = b"manifest"
    (path / "Manifest.db").write_bytes(manifest)
    (path / "payload").write_bytes(b"payload")
    receipt = {
        "schema": 1,
        "writer_exit": 0,
        "backup_udid": device_udid,
        "manifest_sha256": hashlib.sha256(manifest).hexdigest(),
        "payload_hashes": {},
        "finished_at": datetime(2025, 1, 2, tzinfo=timezone.utc).isoformat(),
    }
    (path / ".backup-complete.json").write_text(json.dumps(receipt), encoding="utf-8")
    return path


def test_adoption_marks_legacy_mode_unknown_and_durably_verifies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import iphone_backup.adoption as adoption_module
    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2025, 1, 2, tzinfo=tz or timezone.utc)
    monkeypatch.setattr(adoption_module, "datetime", FrozenDateTime)
    root = tmp_path / "ssd"
    root.mkdir()
    path = legacy_backup(root)
    verifier_calls = []

    def verifier(directory, device_udid):
        verifier_calls.append((directory, device_udid))
        return evidence()

    adopter = LegacyGenerationAdopter(root, FakeGuard(), verifier)
    marker = adopter.adopt(path, slot=Slot.A, device_udid="device-1")
    assert marker.full_backup is None
    assert marker.parent_uuid is None
    assert marker.device_udid == "device-1"
    assert marker.durability is not None
    assert read_marker(path).generation_uuid == marker.generation_uuid
    assert read_marker(path).durability == marker.durability
    assert len(verifier_calls) == 2
    assert marker.created_at == datetime(2025, 1, 2, tzinfo=timezone.utc)


def test_adoption_refuses_unverified_legacy_backup(tmp_path: Path) -> None:
    root = tmp_path / "ssd"
    root.mkdir()
    path = legacy_backup(root)
    adopter = LegacyGenerationAdopter(
        root,
        FakeGuard(),
        lambda directory, udid: VerificationEvidence(),
    )
    with pytest.raises(AdoptionError, match="lacks PAYLOAD_AUDIT"):
        adopter.adopt(path, slot=Slot.A, device_udid="device-1")
    assert not (path / ".iphone-backup-generation.json").exists()


def test_adoption_rejects_marker_for_another_slot(tmp_path: Path) -> None:
    root = tmp_path / "ssd"
    root.mkdir()
    path = legacy_backup(root)
    write_marker(
        path,
        GenerationMarker(
            generation_uuid=str(uuid4()),
            transaction_id=str(uuid4()),
            slot=Slot.B,
            device_udid="device-1",
            backup_format="mobilebackup2",
            tool_version="test",
            created_at=datetime.now(timezone.utc),
            full_backup=None,
            parent_uuid=None,
            verification=evidence(),
        ),
    )
    adopter = LegacyGenerationAdopter(root, FakeGuard(), lambda directory, udid: evidence())
    with pytest.raises(AdoptionError, match="another slot or device"):
        adopter.adopt(path, slot=Slot.A, device_udid="device-1")


def test_adoption_refreshes_durability_evidence_for_current_filesystem(tmp_path: Path) -> None:
    root = tmp_path / "ssd"
    root.mkdir()
    path = legacy_backup(root)
    stale = GenerationMarker(
        generation_uuid=str(uuid4()),
        transaction_id=str(uuid4()),
        slot=Slot.A,
        device_udid="device-1",
        backup_format="mobilebackup2",
        tool_version="old",
        created_at=datetime.now(timezone.utc),
        full_backup=None,
        parent_uuid=None,
        verification=evidence(),
        durability=DurabilityEvidence(
            method="fsync+syncfs",
            filesystem_type="btrfs",
            regular_files=3,
            completed_at=datetime.now(timezone.utc),
        ),
    )
    write_marker(path, stale)
    adopter = LegacyGenerationAdopter(root, FakeGuard(), lambda directory, udid: evidence())

    adopted = adopter.adopt(path, slot=Slot.A, device_udid="device-1")

    assert adopted.generation_uuid == stale.generation_uuid
    assert adopted.durability is not None
    assert adopted.durability.filesystem_type == "ext4"
    assert read_marker(path).durability == adopted.durability


def test_adoption_rejects_generation_mountpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import iphone_backup.adoption as adoption_module

    root = tmp_path / "ssd"
    root.mkdir()
    path = legacy_backup(root)
    monkeypatch.setattr(adoption_module.os.path, "ismount", lambda candidate: Path(candidate) == path)
    adopter = LegacyGenerationAdopter(root, FakeGuard(), lambda directory, udid: evidence())

    with pytest.raises(AdoptionError, match="is a mountpoint, or resides on another filesystem"):
        adopter.adopt(path, slot=Slot.A, device_udid="device-1")
    assert not (path / ".iphone-backup-generation.json").exists()


def test_adoption_mismatch_keeps_marker_incomplete_and_can_be_retried(tmp_path: Path) -> None:
    root = tmp_path / "ssd"
    root.mkdir()
    path = legacy_backup(root)
    calls = 0

    verifier_counts = iter((2, 3, 2, 2))

    def changing_verifier(directory, device_udid):
        return evidence(next(verifier_counts))

    adopter = LegacyGenerationAdopter(root, FakeGuard(), changing_verifier)
    with pytest.raises(AdoptionError, match="file count changed"):
        adopter.adopt(path, slot=Slot.A, device_udid="device-1")

    incomplete = read_marker(path)
    assert incomplete.durability is None
    assert incomplete.verification.file_count == 2

    adopted = adopter.adopt(path, slot=Slot.A, device_udid="device-1")
    assert adopted.durability is not None
    assert adopted.verification.file_count == 2


def test_adoption_rejects_missing_completion_receipt(tmp_path: Path) -> None:
    from iphone_backup.verification import VerificationError
    root = tmp_path / "ssd"
    root.mkdir()
    path = legacy_backup(root)
    (path / ".backup-complete.json").unlink()
    adopter = LegacyGenerationAdopter(root, FakeGuard(), lambda directory, udid: evidence())
    with pytest.raises(AdoptionError, match="no completion receipt"):
        adopter.adopt(path, slot=Slot.A, device_udid="device-1")


def test_adoption_rejects_symlink_completion_receipt(tmp_path: Path) -> None:
    root = tmp_path / "ssd"
    root.mkdir()
    path = legacy_backup(root)
    marker = path / ".backup-complete.json"
    target = tmp_path / "receipt-target.json"
    target.write_bytes(marker.read_bytes())
    marker.unlink()
    marker.symlink_to(target)
    adopter = LegacyGenerationAdopter(root, FakeGuard(), lambda directory, udid: evidence())
    with pytest.raises(AdoptionError, match="not a regular single-link file"):
        adopter.adopt(path, slot=Slot.A, device_udid="device-1")


def test_adoption_rejects_hardlinked_completion_receipt(tmp_path: Path) -> None:
    import os
    root = tmp_path / "ssd"
    root.mkdir()
    path = legacy_backup(root)
    marker = path / ".backup-complete.json"
    target = tmp_path / "receipt-target.json"
    target.write_bytes(marker.read_bytes())
    marker.unlink()
    os.link(target, marker)
    adopter = LegacyGenerationAdopter(root, FakeGuard(), lambda directory, udid: evidence())
    with pytest.raises(AdoptionError, match="not a regular single-link file"):
        adopter.adopt(path, slot=Slot.A, device_udid="device-1")


def test_adoption_rejects_receipt_with_mutated_manifest_digest(tmp_path: Path) -> None:
    from iphone_backup.verification import EncryptedBackupVerifier, VerificationConfig
    root = tmp_path / "ssd"
    root.mkdir()
    path = legacy_backup(root)
    marker = path / ".backup-complete.json"
    receipt = json.loads(marker.read_text(encoding="utf-8"))
    receipt["manifest_sha256"] = "0" * 64
    marker.write_text(json.dumps(receipt), encoding="utf-8")
    verifier = EncryptedBackupVerifier(VerificationConfig(device_udid="device-1"))
    adopter = LegacyGenerationAdopter(root, FakeGuard(), verifier.verify)
    with pytest.raises(AdoptionError, match=r"verification failed \(VerificationError\)"):
        adopter.adopt(path, slot=Slot.A, device_udid="device-1")



def test_adoption_rejects_encrypted_manifest_only_evidence(tmp_path: Path) -> None:
    root = tmp_path / "ssd"
    root.mkdir()
    path = legacy_backup(root)
    manifest_only = replace(
        evidence(),
        level=VerificationLevel.ENCRYPTED_MANIFEST,
    )
    adopter = LegacyGenerationAdopter(root, FakeGuard(), lambda directory, udid: manifest_only)
    with pytest.raises(AdoptionError, match="lacks PAYLOAD_AUDIT"):
        adopter.adopt(path, slot=Slot.A, device_udid="device-1")



def test_adoption_receipt_reader_rejects_count_derived_oversize(tmp_path: Path) -> None:
    root = tmp_path / "ssd"
    root.mkdir()
    path = legacy_backup(root)
    receipt = path / ".backup-complete.json"
    # Two regular files in this fixture: Manifest.db and payload.
    from iphone_backup.verification import receipt_size_limit
    limit = receipt_size_limit(2)
    with receipt.open("r+b") as stream:
        stream.truncate(limit + 1)
    with pytest.raises(AdoptionError, match="manifest-derived size limit"):
        LegacyGenerationAdopter._receipt_finished_at(path, file_count=2)


def test_adoption_receipt_reader_rejects_over_64_mib(tmp_path: Path) -> None:
    from iphone_backup.verification import MAX_RECEIPT_BYTES
    root = tmp_path / "ssd"
    root.mkdir()
    path = legacy_backup(root)
    receipt = path / ".backup-complete.json"
    with receipt.open("r+b") as stream:
        stream.truncate(MAX_RECEIPT_BYTES + 1)
    with pytest.raises(AdoptionError, match="manifest-derived size limit"):
        LegacyGenerationAdopter._receipt_finished_at(path, file_count=1_000_000)

def test_adoption_rejects_receipt_missing_payload_hashes(tmp_path: Path) -> None:
    root = tmp_path / "ssd"
    root.mkdir()
    path = legacy_backup(root)
    receipt_path = path / ".backup-complete.json"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    del receipt["payload_hashes"]
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    adopter = LegacyGenerationAdopter(root, FakeGuard(), lambda directory, udid: evidence())

    with pytest.raises(AdoptionError, match="no per-payload hash map"):
        adopter.adopt(path, slot=Slot.A, device_udid="device-1")
    assert not (path / ".iphone-backup-generation.json").exists()


def test_adoption_rejects_malformed_payload_hashes(tmp_path: Path) -> None:
    root = tmp_path / "ssd"
    root.mkdir()
    path = legacy_backup(root)
    receipt_path = path / ".backup-complete.json"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    receipt["payload_hashes"] = {"not-a-file-id": "0" * 64}
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    adopter = LegacyGenerationAdopter(root, FakeGuard(), lambda directory, udid: evidence())

    with pytest.raises(AdoptionError, match="invalid per-payload hash map"):
        adopter.adopt(path, slot=Slot.A, device_udid="device-1")
    assert not (path / ".iphone-backup-generation.json").exists()

