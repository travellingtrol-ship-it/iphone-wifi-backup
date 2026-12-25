"""Laptop and paired-iPhone battery state probes and floor decisions."""
from __future__ import annotations
import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path

class BatteryReadError(RuntimeError):
    """Battery telemetry could not be read reliably."""

@dataclass(frozen=True)
class BatteryState:
    percent: int | None
    charging: bool | None

@dataclass(frozen=True)
class DeviceBatteryStates:
    laptop: BatteryState
    phone: BatteryState

def read_laptop_battery() -> BatteryState:
    batteries = list(Path("/sys/class/power_supply").glob("BAT*"))
    if not batteries:
        return BatteryState(None, None)
    percents, statuses = [], []
    for battery in batteries:
        try:
            value = int((battery / "capacity").read_text().strip())
            status = (battery / "status").read_text().strip().casefold()
        except (OSError, ValueError):
            continue
        if 0 <= value <= 100:
            percents.append(value)
            statuses.append(status)
    if not percents:
        return BatteryState(None, None)
    ac_sources = list(Path("/sys/class/power_supply").glob("AC*/online"))
    if ac_sources:
        powered = False
        ac_read_succeeded = False
        for source in ac_sources:
            try:
                online = source.read_text().strip() == "1"
                ac_read_succeeded = True
                powered = powered or online
            except OSError:
                continue
        if not ac_read_succeeded:
            powered = any(x in {"charging", "full"} for x in statuses)
    else:
        powered = any(x in {"charging", "full"} for x in statuses)
    return BatteryState(min(percents), powered)

def battery_floor_ok(state: BatteryState, *, floor_percent: int) -> bool:
    return state.charging is True or state.percent is None or state.percent >= floor_percent

async def _read_phone_battery_async(
    host: str, device_udid: str, *, timeout_seconds: float = 15.0
) -> BatteryState:
    async def read() -> BatteryState:
        from pymobiledevice3.lockdown import create_using_mobdev2
        from pymobiledevice3.services.diagnostics import DiagnosticsService
        async with await create_using_mobdev2(host) as lockdown:
            if lockdown.udid.casefold() != device_udid.casefold():
                raise BatteryReadError("connected phone UDID does not match configured device")
            async with DiagnosticsService(lockdown=lockdown) as diagnostics:
                raw = await diagnostics.get_battery()
                if not isinstance(raw, dict):
                    raise BatteryReadError("phone did not report battery information")
                percent = raw.get("CurrentCapacity")
                if isinstance(percent, bool) or not isinstance(percent, int) or not 0 <= percent <= 100:
                    percent = None
                charging_value = raw.get("IsCharging")
                external_value = raw.get("ExternalConnected")
                known = isinstance(charging_value, bool) or isinstance(external_value, bool)
                charging = bool(charging_value is True or external_value is True) if known else None
                return BatteryState(percent, charging)
    try:
        bounded_timeout = max(0.01, float(timeout_seconds))
        return await asyncio.wait_for(read(), timeout=bounded_timeout)
    except asyncio.TimeoutError as exc:
        raise BatteryReadError(
            f"phone battery read timed out after {timeout_seconds:.2f} seconds"
        ) from exc
    except BatteryReadError:
        raise
    except Exception as exc:
        raise BatteryReadError(f"phone battery read failed ({type(exc).__name__})") from exc

def read_phone_battery(
    host: str, device_udid: str, *, timeout_seconds: float = 15.0
) -> BatteryState:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(
            _read_phone_battery_async(host, device_udid, timeout_seconds=timeout_seconds)
        )
    raise BatteryReadError("synchronous battery probe cannot run inside an event loop")

def read_device_batteries(
    host: str, device_udid: str, *, timeout_seconds: float = 15.0
) -> DeviceBatteryStates:
    laptop = read_laptop_battery()
    try:
        phone = read_phone_battery(host, device_udid, timeout_seconds=timeout_seconds)
    except BatteryReadError as exc:
        logging.getLogger("iphone_backup").warning(
            "phone battery telemetry unavailable; treating phone battery as unknown and non-blocking: %s",
            exc,
        )
        phone = BatteryState(None, None)
    return DeviceBatteryStates(laptop, phone)

def device_batteries_floor_ok(states: DeviceBatteryStates, *, laptop_floor_percent: int, phone_floor_percent: int) -> bool:
    return battery_floor_ok(states.laptop, floor_percent=laptop_floor_percent) and battery_floor_ok(states.phone, floor_percent=phone_floor_percent)
