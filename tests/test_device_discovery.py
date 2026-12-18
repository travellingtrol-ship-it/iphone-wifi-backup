import sys
import types

import pytest

from iphone_backup.device_discovery import (
    BonjourDeviceDiscovery,
    DeviceDiscoveryError,
)


class FakeLockdown:
    def __init__(self, udid, version="27.2.1"):
        self.udid = udid
        self.product_version = version
        self.entered = False
        self.exited = False

    async def __aenter__(self):
        self.entered = True
        return self

    async def __aexit__(self, *args):
        self.exited = True
        return False


def install_fake_api(monkeypatch, async_generator_factory):
    package = types.ModuleType("pymobiledevice3")
    lockdown_module = types.ModuleType("pymobiledevice3.lockdown")
    lockdown_module.get_mobdev2_lockdowns = async_generator_factory
    package.lockdown = lockdown_module
    monkeypatch.setitem(sys.modules, "pymobiledevice3", package)
    monkeypatch.setitem(sys.modules, "pymobiledevice3.lockdown", lockdown_module)


def test_discovery_returns_only_requested_paired_udid(monkeypatch) -> None:
    matching = FakeLockdown("device-1")

    async def browse(*, only_paired, timeout):
        assert only_paired is True
        yield "192.0.2.20", FakeLockdown("other-device")
        yield "192.0.2.21", matching

    install_fake_api(monkeypatch, browse)
    found = BonjourDeviceDiscovery("device-1").discover()
    assert found is not None
    assert found.udid == "device-1"
    assert found.host == "192.0.2.21"
    assert found.product_version == "27.2.1"
    assert matching.entered and matching.exited


def test_discovery_returns_none_when_device_is_absent(monkeypatch) -> None:
    async def browse(*, only_paired, timeout):
        if False:
            yield None

    install_fake_api(monkeypatch, browse)
    assert BonjourDeviceDiscovery("device-1").discover() is None


def test_discovery_wraps_api_failures_without_leaking_details(monkeypatch) -> None:
    async def browse(*, only_paired, timeout):
        raise RuntimeError("private connection detail")
        yield None

    install_fake_api(monkeypatch, browse)
    with pytest.raises(DeviceDiscoveryError, match="Bonjour discovery failed"):
        BonjourDeviceDiscovery("device-1").discover()


def test_discovery_rejects_call_inside_existing_event_loop() -> None:
    import asyncio

    async def call():
        with pytest.raises(DeviceDiscoveryError, match="existing event loop"):
            BonjourDeviceDiscovery("device-1").discover()

    asyncio.run(call())


def test_discovery_matches_udid_case_insensitively(monkeypatch) -> None:
    matching = FakeLockdown("abcdef0123456789ABCDEF0123456789")

    async def browse(*, only_paired, timeout):
        assert only_paired is True
        yield "192.0.2.22", matching

    install_fake_api(monkeypatch, browse)
    found = BonjourDeviceDiscovery("ABCDEF0123456789abcdef0123456789").discover()
    assert found is not None
    assert found.udid == matching.udid


def test_discovery_passes_configured_timeout_to_bonjour_browser(monkeypatch) -> None:
    seen = {}

    async def browse(*, only_paired, timeout):
        seen["only_paired"] = only_paired
        seen["timeout"] = timeout
        if False:
            yield None

    install_fake_api(monkeypatch, browse)
    assert BonjourDeviceDiscovery("device-1", timeout_seconds=12.5).discover() is None
    assert seen == {"only_paired": True, "timeout": 12.5}
