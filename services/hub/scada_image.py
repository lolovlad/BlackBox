"""Latest raw Modbus image for the SCADA proxy.

Workers already deliver the register words and coils they read from a machine.
This store keeps those words on the PDU addresses that were actually read.
Scaling, expressions and display names stay in the Hub parser and are not
copied here: SCADA applies its own map.
"""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from typing import Any

from bb_platform.contracts import RawBatch

from .vm_config import normalize_runtime_config


MODBUS_PROTOCOLS = {"modbus_rtu", "modbus_tcp"}


def pdu_address(map_address: int, address_offset: int) -> int:
    """Wire address the RTU/TCP workers request for a map address."""
    return int(map_address) + int(address_offset) - 1


def _native_unit_id(protocol: str, reader: dict[str, Any]) -> int:
    if protocol == "modbus_tcp":
        raw = reader.get("unit_id", reader.get("slave_id", 1))
    else:
        raw = reader.get("slave_id", reader.get("unit_id", 1))
    try:
        unit = int(raw)
    except (TypeError, ValueError):
        unit = 1
    return min(247, max(1, unit))


def exposed_unit_id(protocol: str, reader: dict[str, Any]) -> tuple[int, bool]:
    """Unit id SCADA uses on the black-box Modbus TCP port.

    An empty ``scada_unit_id`` keeps the machine's own slave/unit id.
    """
    raw = reader.get("scada_unit_id")
    if raw not in (None, ""):
        try:
            unit = int(raw)
        except (TypeError, ValueError):
            unit = 0
        if 1 <= unit <= 247:
            return unit, True
    return _native_unit_id(protocol, reader), False


def _normalize_cell(function: int, value: Any) -> int | bool:
    if function in {1, 2}:
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "on", "yes"}
        return bool(int(value))
    return int(value) & 0xFFFF


def _request_spans(requests: list[Any], address_offset: int) -> list[tuple[int, int, int, str]]:
    spans: list[tuple[int, int, int, str]] = []
    for request in requests:
        if not isinstance(request, dict):
            continue
        try:
            function = int(request.get("fc", 3))
            start = pdu_address(int(request.get("address", 0)), address_offset)
            count = int(request.get("count", 1))
        except (TypeError, ValueError):
            continue
        if function not in {1, 2, 3, 4} or count < 1 or start < 0 or start + count > 0x10000:
            continue
        spans.append((function, start, count, str(request.get("name", ""))))
    return spans


def _apply_sources(
    spans: list[tuple[int, int, int, str]],
    sources: dict[str, Any],
    *,
    quality: str,
) -> tuple[set[tuple[int, int]], dict[tuple[int, int], int | bool]]:
    covered: set[tuple[int, int]] = set()
    fresh: dict[tuple[int, int], int | bool] = {}
    for function, start, count, _name in spans:
        for offset in range(count):
            covered.add((function, start + offset))
    if quality == "bad":
        return covered, fresh
    for function, start, count, name in spans:
        raw = sources.get(name) if isinstance(sources, dict) else None
        if not isinstance(raw, list) or not raw:
            for offset in range(count):
                fresh.pop((function, start + offset), None)
            continue
        for offset, value in enumerate(raw[:count]):
            key = (function, start + offset)
            try:
                fresh[key] = _normalize_cell(function, value)
            except (TypeError, ValueError):
                fresh.pop(key, None)
        for offset in range(len(raw), count):
            fresh.pop((function, start + offset), None)
    return covered, fresh


def _compact(covered: set[tuple[int, int]], fresh: dict[tuple[int, int], int | bool]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    by_function: dict[int, set[int]] = {}
    for function, address in covered:
        by_function.setdefault(function, set()).add(address)
    blocks: list[dict[str, Any]] = []
    gaps: list[dict[str, Any]] = []
    for function in sorted(by_function):
        addresses = sorted(by_function[function])
        index = 0
        while index < len(addresses):
            start = addresses[index]
            is_fresh = (function, start) in fresh
            end = start
            values: list[int | bool] = [fresh[(function, start)]] if is_fresh else []
            index += 1
            while index < len(addresses) and addresses[index] == end + 1 and ((function, addresses[index]) in fresh) == is_fresh:
                end = addresses[index]
                if is_fresh:
                    values.append(fresh[(function, end)])
                index += 1
            if is_fresh:
                blocks.append({"fc": function, "address": start, "values": values})
            else:
                gaps.append({"fc": function, "address": start, "count": end - start + 1})
    return blocks, gaps


def _captured_at(value: Any) -> str:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat()
    return str(value)


class ScadaImageStore:
    """In-memory raw images keyed by VM id. Lost on Hub restart; the next poll refills them."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._devices: dict[str, dict[str, Any]] = {}

    def drop(self, vm_id: str) -> None:
        with self._lock:
            self._devices.pop(str(vm_id), None)

    def observe(self, vm: dict[str, Any], document: dict[str, Any], batch: RawBatch, runtime_config: dict[str, Any] | None = None) -> None:
        protocol = str(vm.get("protocol") or getattr(batch.protocol, "value", batch.protocol))
        vm_id = str(vm.get("id") or batch.vm_id)
        if protocol not in MODBUS_PROTOCOLS or not batch.samples:
            self.drop(vm_id)
            return
        config = runtime_config if isinstance(runtime_config, dict) else normalize_runtime_config(vm.get("config"), protocol=protocol)
        reader = config.get("reader") if isinstance(config.get("reader"), dict) else {}
        unit_id, explicit = exposed_unit_id(protocol, reader)
        raw_offset = reader.get("address_offset", 1)
        offset = 1 if raw_offset in (None, "") else int(raw_offset)
        spans = _request_spans(list(document.get("requests") or []), offset)
        sample = batch.samples[-1]
        quality = str(getattr(sample.quality, "value", sample.quality) or "good")
        covered, fresh = _apply_sources(spans, dict(sample.sources or {}), quality=quality)
        record = {
            "vm_id": vm_id,
            "name": str(vm.get("name") or vm_id),
            "protocol": protocol,
            "unit_id": unit_id,
            "explicit": explicit,
            "quality": quality,
            "captured_at": _captured_at(sample.captured_at),
            "covered": covered,
            "fresh": fresh,
        }
        with self._lock:
            self._devices[vm_id] = record

    def snapshot(self, live_ids: set[str] | None = None) -> dict[str, Any]:
        with self._lock:
            if live_ids is not None:
                allowed = {str(item) for item in live_ids}
                for vm_id in list(self._devices):
                    if vm_id not in allowed:
                        self._devices.pop(vm_id, None)
            records = [
                {
                    "vm_id": item["vm_id"],
                    "name": item["name"],
                    "protocol": item["protocol"],
                    "unit_id": item["unit_id"],
                    "explicit": item["explicit"],
                    "quality": item["quality"],
                    "captured_at": item["captured_at"],
                    "covered": set(item["covered"]),
                    "fresh": dict(item["fresh"]),
                }
                for item in self._devices.values()
            ]
        grouped: dict[int, list[dict[str, Any]]] = {}
        for record in records:
            grouped.setdefault(int(record["unit_id"]), []).append(record)
        devices: list[dict[str, Any]] = []
        conflicts: list[dict[str, Any]] = []
        for unit_id in sorted(grouped):
            group = grouped[unit_id]
            if len(group) == 1:
                devices.append(_public_device(group[0]))
                continue
            explicit = [item for item in group if item["explicit"]]
            vm_ids = [str(item["vm_id"]) for item in group]
            if len(explicit) == 1:
                devices.append(_public_device(explicit[0]))
                conflicts.append(
                    {
                        "unit_id": unit_id,
                        "vm_ids": vm_ids,
                        "served_vm_id": str(explicit[0]["vm_id"]),
                        "reason": "implicit_unit_shadowed",
                    }
                )
                continue
            conflicts.append({"unit_id": unit_id, "vm_ids": vm_ids, "served_vm_id": None, "reason": "duplicate_unit"})
        devices.sort(key=lambda item: int(item["unit_id"]))
        return {"devices": devices, "conflicts": conflicts}


def _public_device(record: dict[str, Any]) -> dict[str, Any]:
    blocks, gaps = _compact(record["covered"], record["fresh"])
    return {
        "vm_id": record["vm_id"],
        "name": record["name"],
        "protocol": record["protocol"],
        "unit_id": int(record["unit_id"]),
        "quality": record["quality"],
        "captured_at": record["captured_at"],
        "blocks": blocks,
        "gaps": gaps,
    }


__all__ = ["MODBUS_PROTOCOLS", "ScadaImageStore", "exposed_unit_id", "pdu_address"]
