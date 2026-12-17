"""Paired-device Wi-Fi discovery using pymobiledevice3's Bonjour auth-tag flow."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass


class DeviceDiscoveryError(RuntimeError):
    """The paired iPhone could not be discovered safely."""


@dataclass(frozen=True)
class DiscoveredDevice:
    udid: str
    host: str
    product_version: str


class BonjourDeviceDiscovery:
    def __init__(self, device_udid: str, *, timeout_seconds: float = 8.0):
        if not device_udid:
            raise ValueError("device_udid is required")
        if timeout_seconds <= 0:
            raise ValueError("discovery timeout must be positive")
        self.device_udid = device_udid
        self.timeout_seconds = timeout_seconds

    async def _discover_async(self) -> DiscoveredDevice | None:
        try:
            from pymobiledevice3.lockdown import get_mobdev2_lockdowns
        except ImportError as exc:
            raise DeviceDiscoveryError("pymobiledevice3 Python API is unavailable") from exc

        async def first_match() -> DiscoveredDevice | None:
            iterator = get_mobdev2_lockdowns(only_paired=True, timeout=self.timeout_seconds)
            try:
                async for ip, lockdown in iterator:
                    async with lockdown:
                        actual_udid = lockdown.udid
                        if actual_udid.casefold() != self.device_udid.casefold():
                            continue
                        return DiscoveredDevice(
                            udid=actual_udid,
                            host=ip,
                            product_version=lockdown.product_version,
                        )
                return None
            finally:
                await iterator.aclose()

        try:
            return await asyncio.wait_for(first_match(), timeout=self.timeout_seconds)
        except asyncio.TimeoutError:
            return None
        except Exception as exc:
            raise DeviceDiscoveryError(f"Bonjour discovery failed ({type(exc).__name__})") from exc

    def discover(self) -> DiscoveredDevice | None:
        """Find only this host-paired UDID; never trust an unauthenticated Bonjour name."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(self._discover_async())
        raise DeviceDiscoveryError("synchronous discovery cannot run inside an existing event loop")
