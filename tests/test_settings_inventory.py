import hashlib
from contextlib import nullcontext
from pathlib import Path

import pytest

from iphone_backup.settings_inventory import (
    PyiosbackupSettingsInventory,
    SettingsInventoryError,
)


class FakeEntry:
    def __init__(self, domain, relative_path, content=b"settings"):
        self.domain = domain
        self.relative_path = relative_path
        self.content = content
        self.size = len(content) if isinstance(content, bytes) else None

    def read_bytes(self):
        if isinstance(self.content, Exception):
            raise self.content
        return self.content


class FakeBackup:
    def __init__(self, entries):
        self.entries = entries

    def iter_files(self):
        return iter(self.entries)


class FakeVerifier:
    def __init__(self, backup):
        self.backup = backup

    def open_backup(self, path, device_udid):
        assert device_udid == "device-1"
        return nullcontext(self.backup)


def test_inventory_hashes_only_identifiable_settings_artifacts(tmp_path: Path) -> None:
    entries = [
        FakeEntry("HomeDomain", "Library/Preferences/com.apple.foo.plist", b"home"),
        FakeEntry("RootDomain", "Library/ConfigurationProfiles/profile.plist", b"profile"),
        FakeEntry("AppDomain-com.example.app", "Library/Preferences/settings.plist", b"app"),
        FakeEntry("MediaDomain", "Library/Preferences/ignored.plist", b"media"),
        FakeEntry("HomeDomain", "Library/Caches/cache.db", b"cache"),
    ]
    inventory = PyiosbackupSettingsInventory(FakeVerifier(FakeBackup(entries)))
    result = inventory.inventory(tmp_path / "backup", "device-1")

    assert len(result) == 3
    assert result["HomeDomain/Library/Preferences/com.apple.foo.plist"] == hashlib.sha256(b"home").hexdigest()
    assert result["RootDomain/Library/ConfigurationProfiles/profile.plist"] == hashlib.sha256(b"profile").hexdigest()
    assert result["AppDomain-com.example.app/Library/Preferences/settings.plist"] == hashlib.sha256(b"app").hexdigest()


def test_inventory_fails_closed_when_settings_file_cannot_be_decrypted(tmp_path: Path) -> None:
    entries = [
        FakeEntry("HomeDomain", "Library/Preferences/settings.plist", ValueError("decryption failed"))
    ]
    inventory = PyiosbackupSettingsInventory(FakeVerifier(FakeBackup(entries)))
    with pytest.raises(SettingsInventoryError, match="cannot decrypt settings artifact"):
        inventory.inventory(tmp_path / "backup", "device-1")



def test_inventory_refuses_unbounded_settings_artifact_before_reading(tmp_path: Path) -> None:
    content = b"x" * (4 * 1024 * 1024 + 1)
    entry = FakeEntry("HomeDomain", "Library/Preferences/large.plist", content)
    def forbidden_read():
        raise AssertionError("oversized settings artifact must not be read")
    entry.read_bytes = forbidden_read
    inventory = PyiosbackupSettingsInventory(FakeVerifier(FakeBackup([entry])))
    with pytest.raises(SettingsInventoryError, match="4 MiB"):
        inventory.inventory(tmp_path / "backup", "device-1")
