from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path

import pytest

from iphone_backup.battery import (
    BatteryReadError,
    BatteryState,
    _read_phone_battery_async,
    battery_floor_ok,
    read_device_batteries,
    read_laptop_battery,
)


def test_unreadable_laptop_battery_is_unknown_not_charging(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    battery_dir = tmp_path / "BAT0"
    battery_dir.mkdir()
    original_glob = Path.glob

    def fake_glob(path: Path, pattern: str):
        if str(path) == "/sys/class/power_supply" and pattern == "BAT*":
            return [battery_dir]
        if str(path) == "/sys/class/power_supply" and pattern == "AC*/online":
            return []
        return original_glob(path, pattern)

    monkeypatch.setattr(Path, "glob", fake_glob)
    assert read_laptop_battery() == BatteryState(None, None)


def test_laptop_falls_back_to_charging_status_when_ac_probe_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    battery_dir = tmp_path / "BAT0"
    battery_dir.mkdir()
    (battery_dir / "capacity").write_text("42")
    (battery_dir / "status").write_text("Charging")
    ac_online = tmp_path / "AC" / "online"
    ac_online.parent.mkdir()
    ac_online.write_text("1")
    original_glob = Path.glob
    original_read_text = Path.read_text

    def fake_glob(path: Path, pattern: str):
        if str(path) == "/sys/class/power_supply" and pattern == "BAT*":
            return [battery_dir]
        if str(path) == "/sys/class/power_supply" and pattern == "AC*/online":
            return [ac_online]
        return original_glob(path, pattern)

    def failing_ac_read(path: Path, *args, **kwargs):
        if path == ac_online:
            raise PermissionError("AC state unavailable")
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "glob", fake_glob)
    monkeypatch.setattr(Path, "read_text", failing_ac_read)
    assert read_laptop_battery() == BatteryState(42, True)


def test_unknown_percentage_is_not_mistaken_for_low_battery() -> None:
    assert battery_floor_ok(BatteryState(None, None), floor_percent=30)
    assert not battery_floor_ok(BatteryState(19, False), floor_percent=20)


def test_phone_external_power_status_exempts_percentage_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    package = types.ModuleType("pymobiledevice3")
    package.__path__ = []
    lockdown_module = types.ModuleType("pymobiledevice3.lockdown")
    diagnostics_module = types.ModuleType("pymobiledevice3.services.diagnostics")
    services_module = types.ModuleType("pymobiledevice3.services")
    services_module.__path__ = []

    class Lockdown:
        udid = "device-1"
        async def __aenter__(self):
            return self
        async def __aexit__(self, *_args):
            return None

    async def create_using_mobdev2(_host):
        return Lockdown()

    service_closed = []
    class DiagnosticsService:
        def __init__(self, *, lockdown):
            self.lockdown = lockdown
        async def __aenter__(self):
            return self
        async def __aexit__(self, *_args):
            service_closed.append(True)
        async def get_battery(self):
            return {"CurrentCapacity": 10, "IsCharging": False, "ExternalConnected": True}

    lockdown_module.create_using_mobdev2 = create_using_mobdev2
    diagnostics_module.DiagnosticsService = DiagnosticsService
    monkeypatch.setitem(sys.modules, "pymobiledevice3", package)
    monkeypatch.setitem(sys.modules, "pymobiledevice3.lockdown", lockdown_module)
    monkeypatch.setitem(sys.modules, "pymobiledevice3.services", services_module)
    monkeypatch.setitem(sys.modules, "pymobiledevice3.services.diagnostics", diagnostics_module)

    state = asyncio.run(_read_phone_battery_async("192.0.2.1", "device-1"))
    assert state == BatteryState(10, True)
    assert battery_floor_ok(state, floor_percent=30)
    assert service_closed == [True]


def test_phone_probe_timeout_closes_diagnostics_service(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    package = types.ModuleType("pymobiledevice3")
    package.__path__ = []
    lockdown_module = types.ModuleType("pymobiledevice3.lockdown")
    diagnostics_module = types.ModuleType("pymobiledevice3.services.diagnostics")
    services_module = types.ModuleType("pymobiledevice3.services")
    services_module.__path__ = []
    lockdown_closed = []
    service_closed = []

    class Lockdown:
        udid = "device-1"
        async def __aenter__(self): return self
        async def __aexit__(self, *_args): lockdown_closed.append(True)

    async def create_using_mobdev2(_host): return Lockdown()

    class DiagnosticsService:
        def __init__(self, *, lockdown): self.lockdown = lockdown
        async def __aenter__(self): return self
        async def __aexit__(self, *_args): service_closed.append(True)
        async def get_battery(self): await asyncio.Event().wait()

    lockdown_module.create_using_mobdev2 = create_using_mobdev2
    diagnostics_module.DiagnosticsService = DiagnosticsService
    monkeypatch.setitem(sys.modules, "pymobiledevice3", package)
    monkeypatch.setitem(sys.modules, "pymobiledevice3.lockdown", lockdown_module)
    monkeypatch.setitem(sys.modules, "pymobiledevice3.services", services_module)
    monkeypatch.setitem(sys.modules, "pymobiledevice3.services.diagnostics", diagnostics_module)

    async def timeout(coro, *, timeout):
        task = asyncio.create_task(coro)
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        raise asyncio.TimeoutError

    monkeypatch.setattr("iphone_backup.battery.asyncio.wait_for", timeout)
    with pytest.raises(BatteryReadError, match="timed out"):
        asyncio.run(_read_phone_battery_async("192.0.2.1", "device-1"))
    assert service_closed == [True]
    assert lockdown_closed == [True]


def test_phone_probe_failure_is_unknown_and_preserves_laptop_state(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr("iphone_backup.battery.read_laptop_battery", lambda: BatteryState(80, False))
    def fail(_host, _udid, *, timeout_seconds=15.0):
        raise BatteryReadError("temporary diagnostic failure")
    monkeypatch.setattr("iphone_backup.battery.read_phone_battery", fail)

    with caplog.at_level("WARNING", logger="iphone_backup"):
        states = read_device_batteries("192.0.2.1", "device-1")
    assert states.laptop == BatteryState(80, False)
    assert states.phone == BatteryState(None, None)
    assert "temporary diagnostic failure" in caplog.text
    assert "unknown and non-blocking" in caplog.text
