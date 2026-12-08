"""Register bank served to Modbus TCP masters.

Values are the raw words and bits Hub last received from a machine.
A missing address that the machine map does not cover is illegal.
A covered address with no fresh value means that read failed.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any


GATEWAY_PATH_UNAVAILABLE = 10
GATEWAY_TARGET_FAILED = 11
ILLEGAL_DATA_ADDRESS = 2


def _as_bit(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "on", "yes"}
    return bool(int(value))


def _as_register(value: Any) -> int:
    return int(value) & 0xFFFF


@dataclass
class DeviceImage:
    unit_id: int
    vm_id: str
    name: str
    quality: str
    captured_at: datetime | None
    covered: set[tuple[int, int]] = field(default_factory=set)
    fresh: dict[tuple[int, int], int | bool] = field(default_factory=dict)


class RegisterBank:
    def __init__(self, *, stale_sec: float = 10.0) -> None:
        self.stale_sec = max(0.5, float(stale_sec))
        self._lock = threading.Lock()
        self._devices: dict[int, DeviceImage] = {}
        self.conflicts: list[dict[str, Any]] = []

    def replace(self, payload: dict[str, Any]) -> None:
        devices: dict[int, DeviceImage] = {}
        for item in payload.get("devices") or []:
            if not isinstance(item, dict):
                continue
            try:
                unit_id = int(item.get("unit_id", 0))
            except (TypeError, ValueError):
                continue
            if not 1 <= unit_id <= 247:
                continue
            covered: set[tuple[int, int]] = set()
            fresh: dict[tuple[int, int], int | bool] = {}
            for block in item.get("blocks") or []:
                if not isinstance(block, dict):
                    continue
                self._load_block(block, covered, fresh)
            for gap in item.get("gaps") or []:
                if not isinstance(gap, dict):
                    continue
                self._load_gap(gap, covered)
            devices[unit_id] = DeviceImage(
                unit_id=unit_id,
                vm_id=str(item.get("vm_id") or ""),
                name=str(item.get("name") or unit_id),
                quality=str(item.get("quality") or "bad"),
                captured_at=_parse_time(item.get("captured_at")),
                covered=covered,
                fresh=fresh,
            )
        conflicts = [item for item in (payload.get("conflicts") or []) if isinstance(item, dict)]
        with self._lock:
            self._devices = devices
            self.conflicts = conflicts

    @staticmethod
    def _load_block(block: dict[str, Any], covered: set[tuple[int, int]], fresh: dict[tuple[int, int], int | bool]) -> None:
        try:
            function = int(block.get("fc", 0))
            start = int(block.get("address", 0))
        except (TypeError, ValueError):
            return
        if function not in {1, 2, 3, 4}:
            return
        for index, value in enumerate(block.get("values") or []):
            address = start + index
            if not 0 <= address <= 0xFFFF:
                break
            covered.add((function, address))
            if value is None:
                continue
            try:
                fresh[(function, address)] = _as_bit(value) if function in {1, 2} else _as_register(value)
            except (TypeError, ValueError):
                continue

    @staticmethod
    def _load_gap(gap: dict[str, Any], covered: set[tuple[int, int]]) -> None:
        try:
            function = int(gap.get("fc", 0))
            start = int(gap.get("address", 0))
            count = int(gap.get("count", 0))
        except (TypeError, ValueError):
            return
        if function not in {1, 2, 3, 4} or count < 1:
            return
        for offset in range(count):
            address = start + offset
            if not 0 <= address <= 0xFFFF:
                break
            covered.add((function, address))

    def read(self, unit_id: int, function: int, address: int, count: int, *, now: datetime | None = None) -> list[int | bool] | int:
        moment = now or datetime.now(timezone.utc)
        with self._lock:
            device = self._devices.get(int(unit_id))
            if device is None:
                return GATEWAY_PATH_UNAVAILABLE
            if device.quality == "bad" or _is_stale(device.captured_at, moment, self.stale_sec):
                return GATEWAY_TARGET_FAILED
            covered = set(device.covered)
            fresh = dict(device.fresh)
        addresses = [address + offset for offset in range(count)]
        if any((function, item) not in covered for item in addresses):
            return ILLEGAL_DATA_ADDRESS
        if any((function, item) not in fresh for item in addresses):
            return GATEWAY_TARGET_FAILED
        return [fresh[(function, item)] for item in addresses]


def _parse_time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if not isinstance(value, str) or not value:
        return None
    text = value.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _is_stale(captured_at: datetime | None, now: datetime, stale_sec: float) -> bool:
    if captured_at is None:
        return True
    return (now - captured_at).total_seconds() > stale_sec
