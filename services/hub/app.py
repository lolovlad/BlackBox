from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import logging
import os
import re
import secrets
import shutil
import tempfile
import time
import zipfile
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote
from uuid import UUID

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask
from pydantic import BaseModel, Field, ValidationError

from bb_platform.contracts import AlarmEvent, MapDocument, Quality, RawBatch, ResourceKind, TagSample, VmCommand, VmLifecycle, VmProtocol, VmStatus, WorkerCommandAck, WorkerError, WorkerHeartbeat, WorkerRegister
from bb_platform.parser import _normalize_bit_labels, adapt_legacy_map, diagnose_read, field_channel, field_label, parse_batch

from services.video.retention import measure_video_storage, purge_motion_over_quota
from services.video.settings import CameraSettings, VideoConfig, config_estimates
from .recordings import RecordingError, annotate_entries, crumbs, incident_folder_label, list_recordings, media_type_for, recording_file
from .emergency_rules import validate_rule_expression
from .exports import ExportError, approved_file, merge_camera_segments

from workers.gpio.pins import pins_from_fields

from .config import HubConfig
from .connection import PROFILES, connection_profile, inventory_kinds
from .db import HubRepository, map_body_checksum, map_family_name, snapshot_version
from .discovery import KIND_LABELS, PROTOCOL_RESOURCE_KIND, discover_gpio_resources, discover_resources, discovery_summary, is_usable_can_interface, is_usable_serial_port
from .docker_manager import DockerManager, DockerUnavailable
from .gpio_seed import ensure_gpio_vm, publish_gpio_pins
from .link import vm_link_status
from .monitor import collect_system_monitor, gpio_panel
from .network_config import NetworkConfigError, apply_network, network_status
from .probe import run_probe
from .registry import PROTOCOLS, protocol_spec
from .security import (
    ACCESS_COOKIE,
    REFRESH_COOKIE,
    AccessCookieMiddleware,
    _decode,
    clear_auth_cookies,
    csrf_protect,
    current_user,
    issue_tokens,
    mint_access_from_refresh_token,
    safe_next_path,
    set_auth_cookies,
)
from .state import EventBus
from .storage import ParquetStore, StorageUnavailable, purge_vm_directories
from .telemetry import CHART_POINT_CAP, LIST_PAGE_SIZE, PAGE_SIZE, READ_ROW_CAP, chart_payload, collect_roots, column_defs, describe_sources, excel_csv_value, format_timestamp, page_table, parse_bound, query_measurements, query_window, rows_as_csv
from .scada_image import ScadaImageStore
from .vm_config import normalize_runtime_config

logger = logging.getLogger("blackbox.hub")

HUB_VERSION = "2.0.24"
HUB_VENDOR = "AGK"

PROTOCOL_LABELS = {
    "simulator": "Симулятор",
    "modbus_rtu": "Modbus RTU",
    "modbus_tcp": "Modbus TCP",
    "can": "CAN",
    "gpio": "GPIO",
}
PROTOCOL_ICONS = {
    "simulator": "bi-cpu",
    "modbus_rtu": "bi-usb-plug",
    "modbus_tcp": "bi-ethernet",
    "can": "bi-broadcast",
    "gpio": "bi-toggles",
}
LIFECYCLE_LABELS = {
    "pending": "Ожидает",
    "created": "Создана",
    "starting": "Запускается",
    "running": "Работает",
    "stopping": "Останавливается",
    "stopped": "Остановлена",
    "failed": "Ошибка",
    "unknown": "Неизвестно",
}
LIFECYCLE_LOG_MESSAGES = {
    "pending": "ВМ ожидает запуска",
    "created": "Контейнер создан",
    "starting": "Старт: контейнер запускается",
    "running": "Старт: ВМ запущена",
    "stopping": "Остановка: контейнер останавливается",
    "stopped": "ВМ остановлена",
    "failed": "Ошибка: ВМ не смогла работать",
    "unknown": "Состояние ВМ неизвестно",
}
OPERATOR_LOG_LABELS = {
    "start": "старт",
    "stop": "остановка",
    "restart": "перезапуск",
}
# Poll/protocol faults must not flip the VM to failed: the container is still
# running, and the next heartbeat would immediately record failed → running.
PROTOCOL_ERROR_CODES = {"read_failed", "reader_unavailable"}


class LoginRequest(BaseModel):
    username: str
    password: str


class VmCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    description: str = ""
    protocol: VmProtocol
    preset_id: str | None = None
    map_version: str = Field(min_length=1, max_length=128)
    # ``resources`` is retained as a wire-compatibility alias.  New clients
    # should use the explicit read/storage split.
    resources: list[dict[str, Any]] | None = None
    read_resources: list[dict[str, Any]] | None = None
    storage_resource_id: str | None = None
    limits: dict[str, Any] = Field(default_factory=dict)
    config: dict[str, Any] = Field(default_factory=dict)


class VmPatchRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = None
    map_version: str | None = None
    preset_id: str | None = None
    resources: list[dict[str, Any]] | None = None
    read_resources: list[dict[str, Any]] | None = None
    storage_resource_id: str | None = None
    limits: dict[str, Any] | None = None
    config: dict[str, Any] | None = None
    gpio_pins: list[dict[str, Any]] | None = None


class MapUploadRequest(BaseModel):
    protocol: VmProtocol
    version: str = Field(min_length=1, max_length=128)
    preset_id: str | None = None
    document: dict[str, Any]


class ProbeRequest(BaseModel):
    protocol: VmProtocol
    map_version: str = Field(min_length=1, max_length=128)
    read_resources: list[dict[str, Any]] = Field(default_factory=list)
    config: dict[str, Any] = Field(default_factory=dict)
    vm_id: str | None = None


class ExportJobRequest(BaseModel):
    kind: Literal["incident", "range"]
    incident_id: str | None = None
    vm_ids: list[str] = Field(default_factory=list)
    date_from: str | None = None
    date_to: str | None = None
    sort: Literal["asc", "desc"] = "desc"
    format: Literal["zip", "xlsx"] = "zip"
    include: list[str] = Field(default_factory=list)
    analog_columns: list[str] = Field(default_factory=list)
    discrete_columns: list[str] = Field(default_factory=list)


class VideoStatusItem(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    state: Literal["recording", "preview", "buffering", "stopped", "error"] = "stopped"
    message: str = ""


class VideoStatusBody(BaseModel):
    items: list[VideoStatusItem] = Field(default_factory=list)


class EpisodeEventItem(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    state: Literal["recording", "finished", "error"]
    path: str = ""
    paths: list[str] = Field(default_factory=list, max_length=5000)
    message: str = ""
    started_at: str | None = None
    ended_at: str | None = None


class EmergencyRuleBody(BaseModel):
    vm_id: str | None = None
    name: str = Field(min_length=1, max_length=255)
    expression: str = Field(min_length=1, max_length=2000)


class EpisodeEventBody(BaseModel):
    items: list[EpisodeEventItem] = Field(default_factory=list)


class MotionEdgeItem(BaseModel):
    camera_id: str = Field(min_length=1, max_length=64)
    state: Literal["start", "stop"]
    at: str = ""


class MotionEdgeBody(BaseModel):
    items: list[MotionEdgeItem] = Field(default_factory=list)


class VideoLogItem(BaseModel):
    camera_id: str = Field(min_length=1, max_length=64)
    level: Literal["info", "error"] = "info"
    source: str = "ffmpeg"
    line: str = ""


class VideoLogBody(BaseModel):
    items: list[VideoLogItem] = Field(default_factory=list)


class PreviewBody(BaseModel):
    active: bool = False
    camera: dict[str, Any] | None = None


_CAMERA_ID = re.compile(r"^[A-Za-z0-9_-]+$")


class UserCreateRequest(BaseModel):
    username: str = Field(min_length=1, max_length=255)
    password: str = Field(min_length=8, max_length=1024)
    role: Literal["admin", "operator"] = "operator"


class UserPatchRequest(BaseModel):
    role: Literal["admin", "operator"] | None = None
    disabled: bool | None = None
    password: str | None = Field(default=None, min_length=8, max_length=1024)


class NetworkSettingsRequest(BaseModel):
    ethernet: dict[str, Any]
    wifi: dict[str, Any]


def _exc_message(exc: BaseException) -> str:
    if isinstance(exc, ValidationError):
        errors = exc.errors()
        if errors:
            err = errors[0]
            loc = ".".join(str(part) for part in err.get("loc", ()) if str(part) not in {"__root__", "checksum_matches_document"})
            msg = str(err.get("msg") or exc)
            return f"{loc}: {msg}" if loc else msg
    return str(exc) or type(exc).__name__


def _jsonable(value: Any) -> Any:
    if isinstance(value, BaseException):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


def _problem(code: str, message: str, status_code: int, details: Any = None) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"code": code, "message": message, "details": details, "request_id": secrets.token_hex(8)})


def _as_utc(value: Any) -> datetime:
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value or "").strip()
        if not text:
            dt = datetime.now(timezone.utc)
        else:
            try:
                dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                dt = datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_clock(value: Any) -> str:
    return _as_utc(value).strftime("%Y-%m-%d %H:%M:%S")


def _split_docker_line(line: str) -> tuple[datetime | None, str]:
    text = str(line or "")
    if len(text) > 20 and text[10:11] == "T":
        stamp, _, rest = text.partition(" ")
        try:
            return _as_utc(stamp), rest
        except ValueError:
            pass
    return None, text


def _looks_error(text: str) -> bool:
    lowered = str(text or "").lower()
    return any(token in lowered for token in ("error", "exception", "traceback", "failed", "errno", "critical", "ошибка"))


def _journal_entry(timestamp: Any, source: str, line: str, *, level: str = "info", kind: str = "log") -> dict[str, Any]:
    dt = _as_utc(timestamp)
    return {
        "timestamp": dt.isoformat(),
        "clock": _format_clock(dt),
        "source": source,
        "level": "error" if level == "error" or _looks_error(line) else level,
        "kind": kind,
        "line": str(line or "").strip(),
    }


def _normalize_log_line(text: str) -> str:
    return " ".join(str(text or "").split())


def vm_connection(vm: dict[str, Any]) -> str:
    protocol = str(vm.get("protocol") or "")
    config = vm.get("config") if isinstance(vm.get("config"), dict) else {}
    reader = config.get("reader") if isinstance(config.get("reader"), dict) else {}
    resources = vm.get("read_resources") or vm.get("resources") or []
    paths = [str(item.get("path")) for item in resources if isinstance(item, dict) and item.get("path")]
    if protocol == "modbus_rtu":
        return str(reader.get("port") or (paths[0] if paths else "serial не выбран"))
    if protocol == "modbus_tcp":
        host = str(reader.get("host") or "").strip()
        port = reader.get("tcp_port") or 502
        return f"{host}:{port}" if host else "TCP не настроен"
    if protocol == "can":
        return str(reader.get("can_interface") or "CAN не выбран")
    return "без физического прибора"


def _compose_vm_journal(repo: HubRepository, bus: EventBus, docker_manager: DockerManager, vm: dict[str, Any], *, tail: int) -> dict[str, Any]:
    vm_id = str(vm["id"])
    cap = max(1, min(int(tail), 5000))
    entries: list[dict[str, Any]] = []
    error: str | None = None

    for event in reversed(repo.list_lifecycle_events(vm_id, limit=cap)):
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        to_state = str(event.get("event") or payload.get("to") or "")
        from_state = str(payload.get("from") or "")
        message = LIFECYCLE_LOG_MESSAGES.get(to_state, f"Состояние: {to_state or 'неизвестно'}")
        if from_state and to_state:
            message = f"{message} ({from_state} → {to_state})"
        level = "error" if to_state == VmLifecycle.FAILED.value else "info"
        entries.append(_journal_entry(event.get("created_at"), "lifecycle", message, level=level, kind="lifecycle"))

    try:
        docker_lines = docker_manager.logs(vm, tail=cap) if vm.get("container_id") else []
    except Exception as exc:
        docker_lines = []
        error = str(exc)

    docker_bodies: set[str] = set()
    for line in docker_lines:
        stamp, text = _split_docker_line(line)
        body = text or str(line)
        docker_bodies.add(_normalize_log_line(body))
        entries.append(_journal_entry(stamp or datetime.now(timezone.utc), "worker", body, kind="worker"))

    for item in bus.logs_for(vm_id, limit=cap):
        raw = str(item.get("line") or "")
        stamp, text = _split_docker_line(raw)
        body = text if stamp else raw
        if _normalize_log_line(body) in docker_bodies:
            continue
        source = "worker" if stamp else "hub"
        entries.append(
            _journal_entry(
                stamp or item.get("timestamp"),
                source,
                body,
                level=str(item.get("level") or "info"),
                kind="lifecycle" if body.startswith("Оператор:") else "log",
            )
        )

    last_error = str(vm.get("last_error") or "").strip()
    if last_error and not any(_normalize_log_line(last_error) in _normalize_log_line(item["line"]) for item in entries):
        entries.append(_journal_entry(vm.get("updated_at"), "hub", last_error, level="error", kind="error"))

    entries.sort(key=lambda item: item["timestamp"])
    unique: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for item in entries:
        key = (item["clock"], item["source"], _normalize_log_line(item["line"]))
        if not item["line"] or key in seen:
            continue
        seen.add(key)
        unique.append(item)
    unique = unique[-cap:]
    lines = [f"{item['clock']}  [{item['source']}]  {item['line']}" for item in unique]
    return {"entries": unique, "lines": lines, "error": error, "truncated": len(seen) > cap}


def _vm_json(vm: dict[str, Any]) -> dict[str, Any]:
    return vm


_is_usable_serial_port = is_usable_serial_port


def _discover_resources(data_root: Path, repo: HubRepository | None = None, *, probe_network: bool = False) -> list[dict[str, Any]]:
    """Physical inventory only. TCP is a typed endpoint, not a discovered node."""
    return discover_resources(data_root, include_tcp=False)


def _status_from_vm(vm: dict[str, Any], *, health: str = "unknown", heartbeat_at: datetime | None = None) -> VmStatus:
    now = datetime.now(timezone.utc)
    if heartbeat_at is None and vm.get("heartbeat_at"):
        try:
            heartbeat_at = datetime.fromisoformat(vm["heartbeat_at"])
        except (TypeError, ValueError):
            heartbeat_at = None
    normalized_health = health if health in {"healthy", "unhealthy", "unknown"} else "unknown"
    return VmStatus(vm_id=UUID(vm["id"]), lifecycle=VmLifecycle(vm.get("lifecycle", "unknown")), health=normalized_health, container_id=vm.get("container_id"), heartbeat_at=heartbeat_at, map_version=vm.get("map_version"), config_revision=int(vm.get("config_revision", 0)), last_error=vm.get("last_error"), updated_at=now)


def _approved_resources(repo: HubRepository, resources: list[dict[str, Any]], *, exclude_vm_id: str | None = None) -> list[dict[str, Any]]:
    """Resolve user input to discovered resource metadata.

    Paths supplied by a browser are never trusted; the Docker manager receives
    only the path returned by a resource that an administrator approved.
    """
    resolved: list[dict[str, Any]] = []
    ids: list[str] = []
    for item in resources:
        if not isinstance(item, dict) or not item.get("resource_id"):
            raise HTTPException(422, detail={"code": "resource_id_required", "message": "Each resource needs a resource_id"})
        resource_id = str(item["resource_id"])
        descriptor = repo.resource_by_id(resource_id)
        if descriptor is None or not descriptor["approved"] or not descriptor["available"]:
            raise HTTPException(409, detail={"code": "resource_not_approved", "message": "Resource must be discovered and approved before use", "details": [resource_id]})
        if descriptor["kind"] == ResourceKind.STORAGE.value:
            raise HTTPException(422, detail={"code": "storage_resource_in_read_list", "message": "Storage targets belong in storage_resource_id, not read_resources"})
        ids.append(resource_id)
        resolved.append({"resource_id": resource_id, "kind": descriptor["kind"], "name": descriptor["name"], "path": descriptor.get("path"), "address": descriptor.get("address"), "metadata": descriptor.get("metadata", {})})
    conflicts = repo.resource_conflicts(ids, exclude_vm_id=exclude_vm_id)
    if conflicts:
        raise HTTPException(409, detail={"code": "resource_conflict", "message": "Resource is unavailable or already leased", "details": conflicts})
    return resolved


def _bind_read_resources(repo: HubRepository, resources: list[dict[str, Any]], account_id: int | None, *, exclude_vm_id: str | None = None) -> list[dict[str, Any]]:
    """Approve a discovered device when an admin selects it for a VM."""
    for item in resources or []:
        if not isinstance(item, dict) or not item.get("resource_id"):
            continue
        resource_id = str(item["resource_id"])
        descriptor = repo.resource_by_id(resource_id)
        if descriptor and descriptor.get("available") and not descriptor.get("approved"):
            repo.approve_resource(resource_id, account_id)
    return _approved_resources(repo, resources or [], exclude_vm_id=exclude_vm_id)


def _bind_protocol_read_resources(
    repo: HubRepository,
    protocol: str,
    resources: list[dict[str, Any]],
    account_id: int | None,
    *,
    exclude_vm_id: str | None = None,
) -> list[dict[str, Any]]:
    if not connection_profile(protocol).requires_resource:
        return []
    return _bind_read_resources(repo, resources, account_id, exclude_vm_id=exclude_vm_id)


def _candidates_payload(repo: HubRepository) -> dict[str, list[dict[str, Any]]]:
    leases = repo.list_resource_leases()
    names = {str(vm["id"]): vm.get("name") or vm["id"] for vm in repo.list_vms()}
    grouped: dict[str, list[dict[str, Any]]] = {
        protocol: [] for protocol, profile in PROFILES.items() if profile.discovers
    }
    kind_to_protocol = {kind: protocol for protocol, kind in PROTOCOL_RESOURCE_KIND.items()}
    for item in repo.list_resources():
        if not item.get("available"):
            continue
        protocol = kind_to_protocol.get(str(item.get("kind") or ""))
        if protocol not in grouped:
            continue
        leased = leases.get(str(item["resource_id"]))
        grouped[protocol].append(
            {
                "resource_id": item["resource_id"],
                "kind": item["kind"],
                "name": item["name"],
                "path": item.get("path"),
                "address": item.get("address"),
                "approved": bool(item.get("approved")),
                "available": True,
                "metadata": item.get("metadata") or {},
                "leased_by": leased,
                "leased_name": names.get(leased) if leased else None,
            }
        )
    return grouped


def _approved_storage_resource(repo: HubRepository, resource_id: str | None) -> str:
    resource_id = resource_id or "storage:data"
    descriptor = repo.resource_by_id(resource_id)
    if descriptor is None or descriptor["kind"] != ResourceKind.STORAGE.value or not descriptor["approved"] or not descriptor["available"]:
        raise HTTPException(
            409,
            detail={
                "code": "storage_not_approved",
                "message": "Storage target must be discovered and approved before use",
                "details": [resource_id],
            },
        )
    return resource_id


def _default_storage_id(repo: HubRepository) -> str:
    resources = repo.list_resources()
    for item in resources:
        if (
            item.get("kind") == ResourceKind.STORAGE.value
            and item.get("approved")
            and item.get("available")
            and str((item.get("metadata") or {}).get("device") or "").startswith("nvme")
        ):
            return str(item["resource_id"])
    return "storage:data"


def _video_output_dir(repo: HubRepository, cfg: HubConfig, config: VideoConfig) -> str:
    resource_id = _approved_storage_resource(repo, config.storage_resource_id)
    descriptor = repo.resource_by_id(resource_id) or {}
    base = Path(str(descriptor.get("path") or cfg.data_root))
    return str(base / config.video_subdir)


def purge_video_motion(repo: HubRepository, cfg: HubConfig) -> list[str]:
    """Delete oldest motion files once the video directory is over its quota."""
    config = VideoConfig.model_validate(repo.camera_document())
    if config.motion_quota_gb <= 0:
        return []
    try:
        root = Path(_video_output_dir(repo, cfg, config))
    except HTTPException:
        return []
    busy = {
        (str(item.get("camera_id") or ""), str(item.get("id") or ""))
        for item in repo.open_episodes()
        if not item.get("incident_id")
    }
    removed = purge_motion_over_quota(root, int(config.motion_quota_gb) * 1024 * 1024 * 1024, busy)
    if not removed:
        return []
    paths = [str(path) for path in removed]
    repo.note_purged_motion_files(paths)
    repo.record_audit(None, "video.motion.purge", None, {"count": len(paths)})
    return paths


def _vm_storage_roots(vm: dict[str, Any], repo: HubRepository, cfg: HubConfig) -> list[Path]:
    roots: list[Path] = []
    seen: set[str] = set()

    def add(path: Path | str | None) -> None:
        if not path:
            return
        try:
            resolved = Path(path).resolve()
        except OSError:
            return
        key = str(resolved)
        if key not in seen:
            seen.add(key)
            roots.append(resolved)

    add(cfg.data_root)
    config = vm.get("config") if isinstance(vm.get("config"), dict) else {}
    storage_cfg = config.get("storage") if isinstance(config.get("storage"), dict) else {}
    target_id = storage_cfg.get("target_resource_id") or vm.get("storage_resource_id")
    if target_id:
        descriptor = repo.resource_by_id(str(target_id))
        if descriptor:
            add(descriptor.get("path"))
    for resource in repo.list_resources():
        if resource.get("kind") == ResourceKind.STORAGE.value:
            add(resource.get("path"))
    return roots


def _vm_storage_subdirs(vm: dict[str, Any]) -> list[str]:
    config = vm.get("config") if isinstance(vm.get("config"), dict) else {}
    storage_cfg = config.get("storage") if isinstance(config.get("storage"), dict) else {}
    return [
        str(storage_cfg.get("telemetry_subdir") or "telemetry"),
        str(storage_cfg.get("alarm_subdir") or "alarms"),
        str(storage_cfg.get("backup_subdir") or "backup"),
        str(storage_cfg.get("log_subdir") or "logs"),
    ]


def _validate_reader_allowlist(repo: HubRepository, protocol: str, runtime_config: dict[str, Any], resources: list[dict[str, Any]]) -> None:
    """Bind the physical source the protocol actually uses.

    Serial and CAN lease a discovered node. TCP is a host:port the operator
    types in; there is no inventory of “TCP devices”.
    """
    profile = connection_profile(protocol)
    reader = runtime_config.setdefault("reader", {}) if isinstance(runtime_config, dict) else {}
    if protocol == VmProtocol.SIMULATOR.value:
        return
    by_kind: dict[str, list[dict[str, Any]]] = {}
    for item in resources:
        if isinstance(item, dict) and item.get("kind"):
            by_kind.setdefault(str(item["kind"]), []).append(item)

    if profile.link == "serial":
        serials = by_kind.get(ResourceKind.SERIAL.value, [])
        path = str(serials[0].get("path") or "") if serials else ""
        if not path or not _is_usable_serial_port(path):
            raise HTTPException(
                409,
                detail={
                    "code": "read_resource_required",
                    "message": "Нужен UART вроде /dev/ttyAMA0, /dev/ttyUSB0 или /dev/serial0. /dev/tty — это не порт прибора.",
                },
            )
        reader["port"] = path
        return
    if profile.link == "network":
        host = str(reader.get("host") or "").strip()
        if not host:
            raise HTTPException(422, detail={"code": "tcp_endpoint_required", "message": "Укажите IP или hostname прибора"})
        try:
            port = int(reader.get("tcp_port") or 502)
        except (TypeError, ValueError) as exc:
            raise HTTPException(422, detail={"code": "tcp_endpoint_required", "message": "Укажите TCP-порт прибора"}) from exc
        if port < 1 or port > 65535:
            raise HTTPException(422, detail={"code": "tcp_endpoint_required", "message": "TCP-порт должен быть от 1 до 65535"})
        reader["host"] = host
        reader["tcp_port"] = port
        return
    if profile.link == "can":
        cans = by_kind.get(ResourceKind.CAN.value, [])
        iface = str((cans[0].get("name") if cans else "") or reader.get("can_interface") or "")
        if not cans or not iface or not is_usable_can_interface(iface):
            raise HTTPException(409, detail={"code": "read_resource_required", "message": "Нужен интерфейс вроде can0. Сначала найдите его в форме ВМ."})
        reader["can_interface"] = iface
        return
    if profile.link == "gpio":
        path = str(reader.get("gpio_chip") or "").strip()
        if not path:
            panel = discover_gpio_resources()
            path = str(panel[0].get("path") or "") if panel else ""
        if not path:
            raise HTTPException(409, detail={"code": "gpio_panel_missing", "message": "GPIO панель на этой плате не найдена."})
        reader["gpio_chip"] = path
        return


def _approved_resource_groups(repo: HubRepository) -> dict[str, list[dict[str, Any]]]:
    candidates = _candidates_payload(repo)
    storage = [
        item
        for item in repo.list_resources()
        if item.get("kind") == ResourceKind.STORAGE.value and item.get("approved") and item.get("available")
    ]
    return {
        "serial_resources": candidates.get("modbus_rtu", []),
        "tcp_resources": [],
        "can_resources": candidates.get("can", []),
        "gpio_resources": candidates.get("gpio", []),
        "storage_resources": storage,
    }


def _resource_ids(resources: list[dict[str, Any]] | None) -> list[str]:
    return [str(item["resource_id"]) for item in (resources or []) if isinstance(item, dict) and item.get("resource_id")]


def _page_meta(total: int, page: int, page_size: int) -> dict[str, int]:
    size = max(1, int(page_size))
    pages = max(1, (total + size - 1) // size) if total else 1
    current = min(max(1, int(page)), pages)
    return {"page": current, "total_pages": pages, "total_rows": total, "page_size": size, "offset": (current - 1) * size}


def _page_items(items: list[Any], page: int, page_size: int) -> tuple[list[Any], dict[str, int]]:
    meta = _page_meta(len(items), page, page_size)
    start = meta["offset"]
    return items[start : start + meta["page_size"]], meta


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Merge a partial API config without resetting unrelated VM settings."""
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def create_app(config: HubConfig | None = None, *, docker_client: Any = None) -> FastAPI:
    cfg = config or HubConfig.from_env()
    repo = HubRepository(cfg.db_path)
    repo.bootstrap_admin(cfg.bootstrap_username, cfg.bootstrap_password)
    # The Hub's own metadata/telemetry disk is the safe default destination;
    # unlike removable devices it is available as soon as the service starts.
    repo.upsert_resources(_discover_resources(cfg.data_root, repo, probe_network=False))
    if repo.resource_by_id("storage:data"):
        repo.approve_resource("storage:data", None)
    gpio_map_reloads = ensure_gpio_vm(repo, worker_image=cfg.worker_image_gpio)
    bus = EventBus()
    store = ParquetStore(cfg.data_root / "telemetry", min_free_bytes=cfg.telemetry_min_free_bytes, quota_bytes=cfg.telemetry_quota_bytes)
    docker_manager = DockerManager(docker_client, enabled=cfg.docker_enabled)
    export_tasks: dict[str, asyncio.Task[Any]] = {}

    def _replace_worker_container(vm: dict[str, Any], token: str) -> dict[str, Any]:
        """Recreate the worker so Docker --device matches the current UART/GPIO."""
        vm_id = str(vm["id"])
        if vm.get("container_id"):
            try:
                docker_manager.remove(vm)
            except Exception as exc:
                if not DockerManager.is_not_found(exc):
                    raise
            vm = repo.update_vm(vm_id, {"container_id": None}) or vm
        created = docker_manager.create(vm, token)
        return repo.update_vm(vm_id, {"container_id": created["container_id"], "lifecycle": created["lifecycle"]}) or vm
    templates = Jinja2Templates(directory=str(Path(__file__).resolve().parents[2] / "ui" / "templates"))
    templates.env.globals["app_version"] = HUB_VERSION
    templates.env.globals["app_vendor"] = HUB_VENDOR
    templates.env.globals["kind_labels"] = KIND_LABELS
    templates.env.globals["protocol_labels"] = PROTOCOL_LABELS
    templates.env.globals["protocol_icons"] = PROTOCOL_ICONS
    templates.env.globals["lifecycle_labels"] = LIFECYCLE_LABELS
    templates.env.globals["vm_connection"] = vm_connection
    templates.env.globals["connection_profiles"] = {key: profile.as_dict() for key, profile in PROFILES.items()}

    def _rule_source_namespace(vm_id: str) -> str:
        return "vm_" + "".join(char if char.isalnum() else "_" for char in str(vm_id))

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.repo = repo
        app.state.cfg = cfg
        app.state.bus = bus
        app.state.store = store
        app.state.docker = docker_manager
        app.state.worker_tokens = {}
        app.state.worker_commands = {}
        for vm_id in gpio_map_reloads:
            vm = repo.get_vm(vm_id)
            if vm is None:
                continue
            app.state.worker_commands.setdefault(vm_id, []).append(
                VmCommand(
                    vm_id=UUID(vm_id),
                    action="apply_map",
                    config_revision=int(vm["config_revision"]),
                    map_version=str(vm["map_version"]),
                ).model_dump(mode="json")
            )
            if vm.get("container_id") and docker_manager.client is not None:
                try:
                    await asyncio.to_thread(docker_manager.restart, vm)
                except Exception:
                    logger.exception("Failed to restart GPIO worker %s after UART pin sanitization", vm_id)
        app.state.video_previews = {}
        app.state.log_seen = {}
        # Keep buffers independent per VM, even when several VMs share one
        # approved SSD. ``app.state.store`` remains as a compatibility handle
        # for integrations that used the original default store.
        app.state.storage_stores = {}
        app.state.ingest_pending = {}
        app.state.scada_image = ScadaImageStore()
        app.state.ingest_queue = asyncio.Queue(maxsize=max(1, cfg.queue_size))
        app.state.vm_alerts = {}
        stop_ingest = asyncio.Event()
        rule_queue: asyncio.Queue[TagSample] = asyncio.Queue()
        stop_rules = asyncio.Event()

        def cleanup_exports() -> None:
            export_root = cfg.data_root / ".exports"
            if export_root.is_symlink():
                logger.warning("Skipping export cleanup because %s is a symbolic link", export_root)
                return
            export_root.mkdir(parents=True, exist_ok=True)
            directory = export_root.resolve()
            try:
                directory.relative_to(cfg.data_root.resolve())
            except ValueError:
                logger.warning("Skipping export cleanup outside data root: %s", directory)
                return
            cutoff = time.time() - 7 * 24 * 60 * 60
            for candidate in directory.glob("blackbox_*"):
                try:
                    if candidate.is_file() and not candidate.is_symlink() and candidate.stat().st_mtime < cutoff:
                        candidate.unlink(missing_ok=True)
                except OSError:
                    logger.warning("Could not clean stale export %s", candidate)

        await asyncio.to_thread(cleanup_exports)
        await asyncio.to_thread(repo.cleanup_export_jobs)
        await asyncio.to_thread(repo.backfill_video_segments)
        # Worker retries arrive within seconds; keeping one day is ample for
        # idempotency and prevents this metadata table from growing forever.
        await asyncio.to_thread(repo.purge_ingest_batches, older_than_hours=24, batch_size=10_000)

        def store_for_vm(vm: dict[str, Any], runtime_config: dict[str, Any]) -> ParquetStore:
            storage_cfg = runtime_config.get("storage", {}) if isinstance(runtime_config, dict) else {}
            target_id = str(storage_cfg.get("target_resource_id") or vm.get("storage_resource_id") or "storage:data")
            descriptor = repo.resource_by_id(target_id)
            if descriptor is None or descriptor.get("kind") != ResourceKind.STORAGE.value or not descriptor.get("approved") or not descriptor.get("available"):
                raise StorageUnavailable(f"Storage target is not approved: {target_id}")
            base = Path(descriptor.get("path") or cfg.data_root).resolve()
            device = str((descriptor.get("metadata") or {}).get("device") or "")
            if device.startswith("nvme") and not os.path.ismount(base):
                raise StorageUnavailable(f"Selected NVMe storage is not mounted: {base}")
            subdir = str(storage_cfg.get("telemetry_subdir") or "telemetry")
            root = (base / subdir).resolve()
            try:
                root.relative_to(base)
            except ValueError as exc:
                raise StorageUnavailable("Telemetry directory escapes the approved storage root") from exc
            key = f"{root}|{vm['id']}"
            existing = app.state.storage_stores.get(key)
            if existing is None:
                try:
                    root.mkdir(parents=True, exist_ok=True)
                    with tempfile.NamedTemporaryFile(prefix=".blackbox-write-check-", dir=root) as check:
                        check.write(b"blackbox-storage-check")
                        check.flush()
                        os.fsync(check.fileno())
                except OSError as exc:
                    raise StorageUnavailable(f"Selected storage is not writable: {root}: {exc}") from exc
                existing = ParquetStore(
                    root,
                    min_free_bytes=int(storage_cfg.get("min_free_bytes", cfg.telemetry_min_free_bytes)),
                    quota_bytes=storage_cfg.get("quota_bytes") or cfg.telemetry_quota_bytes,
                )
                app.state.storage_stores[key] = existing
            return existing

        async def process_batch(batch: RawBatch) -> dict[str, Any]:
            idempotency_key = repo.ingest_idempotency_key(str(batch.batch_id), str(batch.vm_id), batch.seq_start)
            with repo.connect() as c:
                exists = c.execute("SELECT 1 FROM ingest_batches WHERE idempotency_key=?", (idempotency_key,)).fetchone()
            if exists:
                return {"ok": True, "duplicate": True, "count": 0}
            document_payload = repo.map_by_version(batch.map_version, getattr(batch.protocol, "value", batch.protocol))
            if document_payload is None:
                return {"error": ("map_not_found", "Map version not found", 422)}
            if not repo.claim_ingest_batch(str(batch.batch_id), str(batch.vm_id), batch.seq_start):
                return {"ok": True, "duplicate": True, "count": 0}
            try:
                vm = repo.get_vm(str(batch.vm_id))
                if vm is None:
                    repo.release_ingest_batch(str(batch.batch_id), str(batch.vm_id), batch.seq_start)
                    return {"error": ("vm_not_found", "VM not found", 404)}
                runtime_config = normalize_runtime_config(vm.get("config", {}), protocol=vm.get("protocol"))
                app.state.scada_image.observe(vm, document_payload, batch, runtime_config)
                parsed = parse_batch(batch, MapDocument(**document_payload))
                runtime_buffer = runtime_config.get("buffer", {})
                runtime_storage = runtime_config.get("storage", {})
            except StorageUnavailable as exc:
                repo.release_ingest_batch(str(batch.batch_id), str(batch.vm_id), batch.seq_start)
                alarm = AlarmEvent(
                    vm_id=batch.vm_id,
                    timestamp=datetime.now(timezone.utc),
                    severity="critical",
                    code="storage_unavailable",
                    message=str(exc),
                    active=True,
                    payload={"storage_resource_id": vm.get("storage_resource_id") if "vm" in locals() and vm else None},
                )
                await bus.publish("alarms", alarm.model_dump(mode="json"))
                await bus.publish_log(str(batch.vm_id), str(exc), level="error")
                return {"error": ("storage_unavailable", str(exc), 503)}
            except ValueError as exc:
                repo.release_ingest_batch(str(batch.batch_id), str(batch.vm_id), batch.seq_start)
                return {"error": ("invalid_batch", str(exc), 422)}
            except Exception:
                repo.release_ingest_batch(str(batch.batch_id), str(batch.vm_id), batch.seq_start)
                raise
            for sample in parsed:
                await bus.publish_tags(sample)
                quality_value = getattr(sample.quality, "value", sample.quality)
                if quality_value == Quality.BAD.value:
                    continue
                vm_key = str(sample.vm_id)
                alert_names = {str(item).strip() for item in sample.alerts if str(item).strip()}
                incident_names = {str(item).strip() for item in sample.incident_alerts if str(item).strip()}
                for event in repo.sync_alarm_edges(
                    vm_key,
                    sample.captured_at,
                    alert_names,
                    kind="alert",
                    incident_names=incident_names,
                ):
                    await _process_alarm_event(sample, event)
                rule_queue.put_nowait(sample)
                protocol_value = getattr(sample.protocol, "value", sample.protocol)
                if protocol_value == VmProtocol.GPIO.value:
                    pins = {str(name) for name, value in sample.discrete.items() if value}
                    for event in repo.sync_alarm_edges(vm_key, sample.captured_at, pins, kind="gpio"):
                        await _process_alarm_event(sample, event)
                app.state.vm_alerts[vm_key] = sorted(alert_names)
            try:
                store = store_for_vm(vm, runtime_config)
                await asyncio.to_thread(
                    lambda: store.append(
                        parsed,
                        flush_rows=int(runtime_buffer.get("ram_rows", 60)),
                        flush_seconds=float(runtime_storage.get("flush_seconds", 5.0)),
                    )
                )
            except StorageUnavailable as exc:
                repo.release_ingest_batch(str(batch.batch_id), str(batch.vm_id), batch.seq_start)
                alarm = AlarmEvent(
                    vm_id=batch.vm_id,
                    timestamp=datetime.now(timezone.utc),
                    severity="critical",
                    code="storage_unavailable",
                    message=str(exc),
                    active=True,
                    payload={"storage_resource_id": vm.get("storage_resource_id")},
                )
                await bus.publish("alarms", alarm.model_dump(mode="json"))
                await bus.publish_log(str(batch.vm_id), str(exc), level="error")
                return {"error": ("storage_unavailable", str(exc), 503)}
            last_quality = parsed[-1].quality if parsed else None
            if parsed and last_quality == Quality.GOOD:
                current = repo.get_vm(str(batch.vm_id))
                if current and current.get("last_error"):
                    cleared = repo.update_vm(str(batch.vm_id), {"last_error": None})
                    if cleared:
                        await bus.publish_status(_status_from_vm(cleared, health="healthy"))
            return {"ok": True, "duplicate": False, "count": len(parsed), "last_seq": parsed[-1].seq}

        async def ingest_loop() -> None:
            while not stop_ingest.is_set() or not app.state.ingest_queue.empty():
                try:
                    batch, future = await asyncio.wait_for(app.state.ingest_queue.get(), timeout=0.5)
                except asyncio.TimeoutError:
                    continue
                try:
                    result = await process_batch(batch)
                    if not future.done():
                        future.set_result(result)
                except Exception as exc:
                    if not future.done():
                        future.set_result({"error": ("ingest_failed", str(exc), 500)})
                finally:
                    vm_key = str(batch.vm_id)
                    app.state.ingest_pending[vm_key] = max(0, app.state.ingest_pending.get(vm_key, 1) - 1)
                    app.state.ingest_queue.task_done()

        async def _publish_alarm_edge(sample: TagSample, event: dict[str, Any]) -> None:
            started = event["state"] == "active"
            kind = str(event.get("kind") or "alert")
            await bus.publish(
                "alarms",
                AlarmEvent(
                    vm_id=sample.vm_id,
                    timestamp=sample.captured_at,
                    severity="warning" if started else "info",
                    code="gpio_alert" if kind == "gpio" else "emergency_rule" if kind == "emergency" else "device_alert",
                    message=str(event["name"]),
                    active=started,
                    payload={"kind": kind, "state": event["state"]},
                ).model_dump(mode="json"),
            )
            vm_key = str(sample.vm_id)
            if kind == "gpio":
                text = f"GPIO активно: {event['name']}" if started else f"GPIO снято: {event['name']}"
            elif kind == "emergency":
                text = f"Правило аварии сработало: {event['name']}" if started else f"Правило аварии снято: {event['name']}"
            else:
                text = f"Алерт прибора: {event['name']}" if started else f"Алерт снят: {event['name']}"
            await bus.publish_log(vm_key, text, level="error" if started else "info")

        async def _close_vm_alarms(vm_id: str) -> None:
            now = datetime.now(timezone.utc)
            app.state.vm_alerts[vm_id] = []
            current = repo.get_vm(vm_id) or {}
            sample = TagSample(
                vm_id=UUID(vm_id),
                seq=0,
                captured_at=now,
                map_version=str(current.get("map_version") or "stopped"),
                protocol=current.get("protocol") or VmProtocol.SIMULATOR,
            )
            for event in await asyncio.to_thread(repo.close_vm_alarms, vm_id, now):
                await _process_alarm_event(sample, event)

        async def _process_alarm_event(sample: TagSample, event: dict[str, Any]) -> None:
            if not event.get("classification_changed"):
                await _publish_alarm_edge(sample, event)
            if not event.get("triggers_incident"):
                return
            await _associate_incident(
                str(sample.vm_id),
                event,
                sample.captured_at,
            )

        async def _associate_incident(
            vm_id: str,
            event: dict[str, Any],
            created_at: datetime,
        ) -> dict[str, Any] | None:
            """Merge controller alarms and custom rules into one VM incident."""
            video_config = VideoConfig.model_validate(await asyncio.to_thread(repo.camera_document))
            kind = "emergency" if str(event.get("kind") or "") == "emergency" else "alert"
            if event["state"] == "active":
                return await asyncio.to_thread(
                    repo.register_incident_start,
                    vm_id,
                    name=str(event["name"]),
                    kind=kind,
                    created_at=created_at,
                    camera_ids=[camera.id for camera in video_config.cameras if camera.enabled and camera.url],
                    pre_seconds=video_config.incident_pre_sec,
                    post_seconds=video_config.incident_post_sec,
                )
            return await asyncio.to_thread(
                repo.register_incident_end,
                vm_id,
                name=str(event["name"]),
                kind=kind,
                created_at=created_at,
                post_seconds=video_config.incident_post_sec,
                has_active=bool(event.get("has_active", False)),
            )

        def _evaluate_rules_sync(sample: TagSample) -> list[dict[str, Any]]:
            latest_by_vm: dict[str, TagSample] = {}
            vms = repo.list_vms()
            known_vm_ids = {str(vm["id"]) for vm in vms}
            for vm in vms:
                vm_id = str(vm["id"])
                latest = bus.latest_good_tags(vm_id) or bus.latest_tags(vm_id)
                if latest is not None:
                    latest_by_vm[vm_id] = latest
            latest_by_vm[str(sample.vm_id)] = sample

            values: dict[str, Any] = {}
            for vm_id, latest in latest_by_vm.items():
                prefix = _rule_source_namespace(vm_id)
                source_values = dict(latest.tags)
                source_values.update(latest.analog)
                source_values.update(latest.discrete)
                source_values["active_alarms"] = list(latest.alerts)
                values.update({f"{prefix}.{key}": value for key, value in source_values.items()})

            transitions: list[dict[str, Any]] = []
            scoped_vm_ids = {
                str(rule["vm_id"])
                for rule in repo.list_emergency_rules()
                if rule.get("vm_id") and str(rule["vm_id"]) in known_vm_ids
            }
            for owner_vm_id in scoped_vm_ids:
                owner_values = dict(values)
                owner = latest_by_vm.get(owner_vm_id)
                if owner is not None:
                    owner_values.update(owner.tags)
                    owner_values.update(owner.analog)
                    owner_values.update(owner.discrete)
                    owner_values["active_alarms"] = list(owner.alerts)
                for event in repo.evaluate_emergency_rules(
                    owner_vm_id,
                    sample.captured_at,
                    owner_values,
                    rule_scope="scoped",
                ):
                    transitions.append({**event, "kind": "emergency", "vm_id": owner_vm_id})

            current_vm_id = str(sample.vm_id)
            legacy_values = dict(values)
            legacy_values.update(sample.tags)
            legacy_values.update(sample.analog)
            legacy_values.update(sample.discrete)
            legacy_values["active_alarms"] = list(sample.alerts)
            for event in repo.evaluate_emergency_rules(
                current_vm_id,
                sample.captured_at,
                legacy_values,
                rule_scope="global",
            ):
                transitions.append({**event, "kind": "emergency", "vm_id": current_vm_id})
            return transitions

        async def rule_loop() -> None:
            while not stop_rules.is_set() or not rule_queue.empty():
                try:
                    sample = await asyncio.wait_for(rule_queue.get(), timeout=0.5)
                except asyncio.TimeoutError:
                    continue
                try:
                    transitions = await asyncio.to_thread(_evaluate_rules_sync, sample)
                    for event in transitions:
                        target_vm_id = str(event.get("vm_id") or sample.vm_id)
                        event_sample = sample if target_vm_id == str(sample.vm_id) else sample.model_copy(update={"vm_id": UUID(target_vm_id)})
                        await _publish_alarm_edge(event_sample, event)
                        try:
                            event["triggers_incident"] = True
                            incident = await _associate_incident(target_vm_id, event, sample.captured_at)
                            if event["state"] == "active" and incident is not None:
                                await asyncio.to_thread(repo.link_emergency_event_incident, event["id"], str(incident["id"]))
                        except Exception:
                            logger.exception("Failed to associate emergency rule event with incident")
                except Exception:
                    logger.exception("Emergency rule evaluation failed")
                finally:
                    rule_queue.task_done()

        ingest_task = asyncio.create_task(ingest_loop())
        rule_task = asyncio.create_task(rule_loop())

        async def recover_open_incidents() -> None:
            open_vm_ids = {
                str(item["vm_id"])
                for item in await asyncio.to_thread(repo.list_incidents, limit=500)
                if item.get("state") in {"active", "finishing"}
            }
            for trigger in await asyncio.to_thread(repo.list_incident_triggers):
                vm_id = str(trigger["vm_id"])
                if vm_id in open_vm_ids:
                    continue
                try:
                    started_at = datetime.fromisoformat(str(trigger["started_at"]).replace("Z", "+00:00"))
                    await _associate_incident(
                        vm_id,
                        {
                            "name": trigger["name"],
                            "kind": trigger["source_kind"],
                            "state": "active",
                            "triggers_incident": True,
                        },
                        started_at,
                    )
                    open_vm_ids.add(vm_id)
                except Exception:
                    logger.exception("Failed to recover incident for VM %s", vm_id)

        await recover_open_incidents()
        stop_reconciler = asyncio.Event()
        stop_system = asyncio.Event()

        def _system_payload() -> dict[str, Any]:
            payload = collect_system_monitor(cfg.data_root)
            vms = repo.list_vms()
            latest = {str(vm["id"]): sample for vm in vms if (sample := bus.latest_tags(str(vm["id"]))) is not None}
            gpio_documents = {
                str(vm["id"]): repo.map_by_version(str(vm.get("map_version") or ""), "gpio") or {}
                for vm in vms
                if str(vm.get("protocol") or "") == "gpio"
            }
            gpio = gpio_panel(vms, latest, gpio_documents)
            payload["gpio_items"] = gpio["items"]
            payload["gpio_time"] = gpio["updated_at"]
            payload["server_time"] = datetime.now().astimezone().strftime("%d.%m.%Y %H:%M:%S")
            return payload

        async def system_loop() -> None:
            last_export_cleanup = time.monotonic()
            last_ingest_cleanup = time.monotonic()
            while not stop_system.is_set():
                try:
                    await bus.publish("system", _system_payload())
                    if time.monotonic() - last_export_cleanup >= 3600:
                        await asyncio.to_thread(cleanup_exports)
                        await asyncio.to_thread(repo.cleanup_export_jobs)
                        last_export_cleanup = time.monotonic()
                    if time.monotonic() - last_ingest_cleanup >= 60:
                        await asyncio.to_thread(repo.purge_ingest_batches, older_than_hours=24, batch_size=10_000)
                        last_ingest_cleanup = time.monotonic()
                except Exception:
                    logger.exception("system monitor publish failed")
                try:
                    await asyncio.wait_for(stop_system.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    pass

        system_task = asyncio.create_task(system_loop())

        async def video_retention_loop() -> None:
            while not stop_system.is_set():
                try:
                    await asyncio.to_thread(purge_video_motion, repo, cfg)
                except Exception:
                    logger.exception("video retention failed")
                try:
                    await asyncio.wait_for(stop_system.wait(), timeout=60)
                except asyncio.TimeoutError:
                    pass

        retention_task = asyncio.create_task(video_retention_loop())

        async def reconcile() -> None:
            while not stop_reconciler.is_set():
                if docker_manager.client is not None:
                    for vm in repo.list_vms():
                        try:
                            token = app.state.worker_tokens.get(vm["id"])
                            if not token and vm.get("container_id"):
                                try:
                                    token = await asyncio.to_thread(docker_manager.bootstrap_token, vm)
                                except Exception:
                                    token = None
                            if token:
                                app.state.worker_tokens[vm["id"]] = token
                            # A container may disappear after a manual Docker
                            # cleanup.  Desired state remains authoritative, so
                            # recreate it before attempting to start it.
                            if not vm.get("container_id"):
                                if vm.get("desired_state") != "running":
                                    repo.release_resource_leases(vm["id"])
                                    if vm.get("lifecycle") != VmLifecycle.STOPPED.value or vm.get("last_error"):
                                        updated = repo.update_vm(vm["id"], {"lifecycle": VmLifecycle.STOPPED.value, "last_error": None})
                                        if updated:
                                            await bus.publish_status(_status_from_vm(updated))
                                    continue
                                initial_resource_ids = _resource_ids(vm.get("read_resources", vm.get("resources", [])))
                                conflicts = repo.resource_conflicts(initial_resource_ids, exclude_vm_id=vm["id"])
                                if not conflicts:
                                    conflicts = repo.acquire_resource_leases(vm["id"], initial_resource_ids)
                                if conflicts:
                                    updated = repo.update_vm(
                                        vm["id"],
                                        {
                                            "lifecycle": VmLifecycle.FAILED.value,
                                            "last_error": f"Resource conflict: {', '.join(conflicts)}",
                                        },
                                    )
                                    if updated:
                                        await bus.publish_status(_status_from_vm(updated, health="unhealthy"))
                                    continue
                                token = app.state.worker_tokens.setdefault(vm["id"], secrets.token_urlsafe(32))
                                created = await asyncio.to_thread(docker_manager.create, vm, token)
                                vm = repo.update_vm(vm["id"], {"container_id": created["container_id"], "lifecycle": created["lifecycle"], "last_error": None}) or vm
                            inspected = await asyncio.to_thread(docker_manager.inspect, vm)
                            if vm.get("container_id"):
                                try:
                                    lines = await asyncio.to_thread(docker_manager.logs, vm, tail=500)
                                    seen = app.state.log_seen.setdefault(vm["id"], set())
                                    for line in lines:
                                        if line not in seen:
                                            await bus.publish_log(vm["id"], line)
                                    app.state.log_seen[vm["id"]] = set(lines[-500:])
                                except Exception:
                                    pass
                            desired = vm.get("desired_state", "stopped")
                            actual = inspected.get("lifecycle")
                            resource_ids = _resource_ids(vm.get("read_resources", vm.get("resources", [])))
                            if desired == "running":
                                conflicts = repo.resource_conflicts(resource_ids, exclude_vm_id=vm["id"])
                                if not conflicts:
                                    conflicts = repo.acquire_resource_leases(vm["id"], resource_ids)
                                if conflicts:
                                    updated = repo.update_vm(
                                        vm["id"],
                                        {
                                            "lifecycle": VmLifecycle.FAILED.value,
                                            "last_error": f"Resource conflict: {', '.join(conflicts)}",
                                        },
                                    )
                                    if updated:
                                        await bus.publish_status(_status_from_vm(updated, health="unhealthy"))
                                    continue
                            else:
                                repo.release_resource_leases(vm["id"])
                            if desired == "running" and actual in {VmLifecycle.CREATED.value, VmLifecycle.STOPPED.value, VmLifecycle.FAILED.value, VmLifecycle.UNKNOWN.value}:
                                await asyncio.to_thread(docker_manager.start, vm)
                                inspected = await asyncio.to_thread(docker_manager.inspect, vm)
                                actual = inspected.get("lifecycle")
                            elif desired == "stopped" and actual == VmLifecycle.RUNNING.value:
                                await asyncio.to_thread(docker_manager.stop, vm)
                                inspected = await asyncio.to_thread(docker_manager.inspect, vm)
                                actual = inspected.get("lifecycle")
                            values: dict[str, Any] = {}
                            if actual != vm.get("lifecycle"):
                                values["lifecycle"] = actual
                            docker_error = inspected.get("error") or None
                            if docker_error and docker_error != vm.get("last_error"):
                                values["last_error"] = docker_error
                            if values:
                                updated = repo.update_vm(vm["id"], values)
                                if updated:
                                    await bus.publish_status(_status_from_vm(updated, health=inspected.get("health", "unknown")))
                        except Exception as exc:
                            if DockerManager.is_not_found(exc):
                                # Clear a stale id so the next reconciliation
                                # can recreate a desired-running worker.
                                if vm.get("desired_state") == "running":
                                    repo.update_vm(vm["id"], {"container_id": None, "lifecycle": VmLifecycle.PENDING.value, "last_error": str(exc)})
                                else:
                                    repo.release_resource_leases(vm["id"])
                                    updated = repo.update_vm(vm["id"], {"container_id": None, "lifecycle": VmLifecycle.STOPPED.value, "last_error": None})
                                    if updated:
                                        await bus.publish_status(_status_from_vm(updated))
                                continue
                            repo.release_resource_leases(vm["id"])
                            updated = repo.update_vm(vm["id"], {"lifecycle": VmLifecycle.UNKNOWN.value, "last_error": str(exc)})
                            if updated:
                                await bus.publish_status(_status_from_vm(updated))
                try:
                    await asyncio.wait_for(stop_reconciler.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    pass

        reconciler_task = asyncio.create_task(reconcile())
        app.state.close_vm_alarms = _close_vm_alarms
        yield
        stop_system.set()
        await system_task
        await retention_task
        await app.state.ingest_queue.join()
        for target_store in app.state.storage_stores.values():
            try:
                target_store.flush()
            except StorageUnavailable:
                pass
        stop_ingest.set()
        await ingest_task
        await rule_queue.join()
        stop_rules.set()
        await rule_task
        stop_reconciler.set()
        await reconciler_task
        try:
            store.flush()
        except StorageUnavailable:
            pass

    app = FastAPI(title="BlackBox Hub", version=HUB_VERSION, lifespan=lifespan)
    app.add_middleware(AccessCookieMiddleware, repo=repo, cfg=cfg)
    app.mount("/static", StaticFiles(directory=str(Path(__file__).resolve().parents[2] / "ui" / "static")), name="static")

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        return _problem("validation_error", "Request validation failed", 422, _jsonable(exc.errors()))

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        detail = exc.detail if isinstance(exc.detail, dict) else {"message": str(exc.detail)}
        return _problem(str(detail.get("code", "http_error")), str(detail.get("message", "Request failed")), exc.status_code, detail.get("details"))

    @app.exception_handler(Exception)
    async def unhandled_error(request: Request, exc: Exception):
        logger.exception("Unhandled error on %s %s", request.method, request.url.path)
        return _problem("internal_error", "Internal server error", 500)

    def _adopt_map_revision(protocol: str, previous_versions: list[str], snapshot: str) -> None:
        seen: set[str] = set()
        commands = getattr(app.state, "worker_commands", None)
        for previous in previous_versions:
            if not previous or previous == snapshot or previous in seen:
                continue
            seen.add(previous)
            for vm in repo.vms_using_map(previous, protocol):
                updated = repo.update_vm(str(vm["id"]), {"map_version": snapshot})
                if updated is None or commands is None:
                    continue
                running = updated.get("desired_state") == "running" or updated.get("lifecycle") in {
                    VmLifecycle.STARTING.value,
                    VmLifecycle.RUNNING.value,
                }
                if running:
                    commands.setdefault(str(vm["id"]), []).append(
                        VmCommand(
                            vm_id=UUID(str(vm["id"])),
                            action="apply_map",
                            config_revision=int(updated["config_revision"]),
                            map_version=snapshot,
                        ).model_dump(mode="json")
                    )

    def _publish_map_document(document_payload: dict[str, Any], *, protocol: VmProtocol, preset_id: str | None, version: str, account: dict[str, Any]) -> MapDocument:
        family = map_family_name(version)
        if not family:
            raise HTTPException(422, detail={"code": "invalid_map", "message": "Укажите название карты"})
        try:
            preview = adapt_legacy_map(document_payload, protocol=protocol, preset_id=preset_id, version=family)
        except (ValueError, ValidationError, TypeError) as exc:
            raise HTTPException(422, detail={"code": "invalid_map", "message": _exc_message(exc)}) from exc
        incoming = map_body_checksum(preview.model_dump(mode="json"))
        family_rows = repo.maps_in_family(family, protocol.value)
        for row in family_rows:
            if map_body_checksum(row["document"]) != incoming:
                continue
            current = MapDocument.model_validate(row["document"])
            return current.model_copy(update={"name": row["name"], "revision": int(row["revision"])})
        revision = 1 + max((int(row["revision"]) for row in family_rows), default=0)
        document = None
        for _ in range(50):
            snapshot = snapshot_version(family, revision)
            if len(snapshot) > 128:
                raise HTTPException(422, detail={"code": "invalid_map", "message": "Название карты слишком длинное"})
            try:
                document = adapt_legacy_map(document_payload, protocol=protocol, preset_id=preset_id, version=snapshot)
            except (ValueError, ValidationError, TypeError) as exc:
                raise HTTPException(422, detail={"code": "invalid_map", "message": _exc_message(exc)}) from exc
            document = document.model_copy(update={"name": family, "revision": revision})
            try:
                repo.save_map(document.model_dump(mode="json"))
                break
            except ValueError:
                revision += 1
                document = None
        if document is None:
            raise HTTPException(409, detail={"code": "map_immutable", "message": "Не удалось сохранить следующую версию карты"})
        if revision > 1:
            _adopt_map_revision(protocol.value, [str(row["version"]) for row in family_rows], document.version)
        repo.record_audit(int(account["id"]), "map.publish", document.version, {"checksum": document.checksum, "name": family, "revision": revision})
        return document

    def admin(request: Request):
        account = current_user(request, repo, cfg)
        if account["role"] != "admin":
            raise HTTPException(403, detail={"code": "forbidden", "message": "Admin role required"})
        return account

    def user(request: Request):
        return current_user(request, repo, cfg)

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok", "service": "hub"}

    @app.get("/api/v1/protocols")
    async def protocols(account=Depends(user)):
        return {
            "items": [
                {
                    "protocol": spec.protocol.value,
                    "enabled": spec.enabled,
                    "worker_kind": spec.worker_kind,
                    "description": spec.description,
                    "connection": connection_profile(spec.protocol).as_dict(),
                }
                for spec in PROTOCOLS
            ]
        }

    @app.get("/api/v1/connections")
    async def connections(account=Depends(user)):
        vms = repo.list_vms()
        items = await asyncio.gather(
            *[asyncio.to_thread(vm_link_status, vm, bus.latest_tags(str(vm["id"]))) for vm in vms]
        )
        return {"items": list(items)}

    @app.post("/api/v1/auth/login")
    async def login(payload: LoginRequest):
        account = repo.authenticate(payload.username.strip(), payload.password)
        if account is None:
            return _problem("invalid_credentials", "Invalid username or password", 401)
        access, refresh, _sid = issue_tokens(repo, cfg, account)
        out = JSONResponse({"ok": True, "user": {"id": account["id"], "username": account["username"], "role": account["role"]}})
        set_auth_cookies(out, access, refresh, secrets.token_urlsafe(24), secure=cfg.cookie_secure, access_ttl=cfg.access_ttl_seconds, refresh_ttl=cfg.refresh_ttl_seconds)
        return out

    @app.post("/api/v1/auth/refresh")
    async def refresh(request: Request):
        token = request.cookies.get(REFRESH_COOKIE)
        if not token:
            return _problem("auth_required", "Refresh token required", 401)
        payload = _decode(token, cfg, "refresh")
        sid = str(payload.get("sid", ""))
        if not sid or not repo.refresh_token_matches(sid, hashlib.sha256(token.encode()).hexdigest()):
            return _problem("invalid_token", "Refresh token revoked or expired", 401)
        session = repo.refresh_session(sid)
        if session is None:
            return _problem("invalid_token", "Refresh session not found", 401)
        repo.revoke_session(sid)
        access, new_refresh, _ = issue_tokens(repo, cfg, session)
        out = JSONResponse({"ok": True})
        set_auth_cookies(out, access, new_refresh, secrets.token_urlsafe(24), secure=cfg.cookie_secure, access_ttl=cfg.access_ttl_seconds, refresh_ttl=cfg.refresh_ttl_seconds)
        return out

    @app.post("/api/v1/auth/logout", dependencies=[Depends(csrf_protect)])
    async def logout(request: Request):
        token = request.cookies.get(REFRESH_COOKIE)
        if token:
            try:
                payload = _decode(token, cfg, "refresh")
                if payload.get("sid"):
                    repo.revoke_session(str(payload["sid"]))
            except HTTPException:
                pass
        out = JSONResponse({"ok": True})
        clear_auth_cookies(out, secure=cfg.cookie_secure)
        return out

    @app.get("/api/v1/auth/me")
    async def me(account=Depends(user)):
        return {"id": account["id"], "username": account["username"], "role": account["role"]}

    @app.get("/api/v1/vms")
    async def list_vms(account=Depends(user)):
        return {"items": [_vm_json(x) for x in repo.list_vms()]}

    @app.post("/api/v1/vms", dependencies=[Depends(csrf_protect)])
    async def create_vm(payload: VmCreateRequest, account=Depends(admin)):
        spec = protocol_spec(payload.protocol)
        if not spec.enabled:
            raise HTTPException(422, detail={"code": "protocol_unsupported", "message": spec.description})
        try:
            runtime_config = normalize_runtime_config(payload.config, protocol=payload.protocol.value)
        except ValidationError as exc:
            raise HTTPException(422, detail={"code": "invalid_vm_config", "message": "Invalid VM reader/storage configuration", "details": exc.errors()}) from exc
        if repo.map_by_version(payload.map_version, payload.protocol.value) is None:
            raise HTTPException(422, detail={"code": "map_not_found", "message": "Map version not found"})
        read_input = payload.read_resources if payload.read_resources is not None else (payload.resources or [])
        resources = _bind_protocol_read_resources(repo, payload.protocol.value, read_input, int(account["id"]))
        _validate_reader_allowlist(repo, payload.protocol.value, runtime_config, resources)
        requested_storage = payload.storage_resource_id
        explicit_storage = payload.config.get("storage") if isinstance(payload.config.get("storage"), dict) else {}
        if requested_storage is None and not explicit_storage.get("target_resource_id") and not payload.config.get("storage_target_id"):
            requested_storage = _default_storage_id(repo)
        storage_id = _approved_storage_resource(repo, requested_storage or runtime_config["storage"]["target_resource_id"])
        runtime_config["storage"]["target_resource_id"] = storage_id
        image = {
            VmProtocol.SIMULATOR: cfg.worker_image_simulator,
            VmProtocol.MODBUS_RTU: cfg.worker_image_rtu,
            VmProtocol.MODBUS_TCP: cfg.worker_image_tcp,
            VmProtocol.GPIO: cfg.worker_image_gpio,
        }.get(payload.protocol)
        if image is None:
            raise HTTPException(422, detail={"code": "protocol_unsupported", "message": "No worker image is configured for this protocol"})
        try:
            vm = repo.create_vm({
                "name": payload.name,
                "description": payload.description,
                "protocol": payload.protocol.value,
                "preset_id": payload.preset_id,
                "map_version": payload.map_version,
                "read_resources": resources,
                "storage_resource_id": storage_id,
                "limits": payload.limits,
                "config": runtime_config,
                "worker_image": image,
            })
        except Exception as exc:
            return _problem("vm_create_failed", str(exc), 409)
        repo.record_audit(int(account["id"]), "vm.create", vm["id"], {"protocol": vm["protocol"], "map_version": vm["map_version"]})
        await bus.publish_log(
            vm["id"],
            f"ВМ создана · {PROTOCOL_LABELS.get(vm['protocol'], vm['protocol'])} · карта {vm['map_version']}",
        )
        return vm

    @app.post("/api/v1/vms/probe", dependencies=[Depends(csrf_protect)])
    async def probe_vm(payload: ProbeRequest, account=Depends(admin)):
        try:
            runtime_config = normalize_runtime_config(payload.config, protocol=payload.protocol.value)
        except ValidationError as exc:
            raise HTTPException(422, detail={"code": "invalid_vm_config", "message": "Invalid VM reader/storage configuration", "details": exc.errors()}) from exc
        document_payload = repo.map_by_version(payload.map_version, payload.protocol.value)
        if document_payload is None:
            raise HTTPException(422, detail={"code": "map_not_found", "message": "Сначала выберите карту этого протокола"})
        profile = connection_profile(payload.protocol.value)
        if not profile.probe_read:
            raise HTTPException(422, detail={"code": "probe_unsupported", "message": "Для этого протокола нет тестового чтения"})
        reader = runtime_config.setdefault("reader", {})
        descriptor = None
        if profile.requires_resource:
            selected = payload.read_resources[0] if payload.read_resources else None
            if isinstance(selected, dict) and selected.get("resource_id"):
                descriptor = repo.resource_by_id(str(selected["resource_id"]))
                if descriptor is None or not descriptor.get("available"):
                    raise HTTPException(
                        409,
                        detail={"code": "resource_not_found", "message": f"Сначала нажмите «{profile.scan_label or 'Найти порты'}» и выберите устройство из списка"},
                    )
                if profile.resource_kind and descriptor.get("kind") != profile.resource_kind:
                    raise HTTPException(409, detail={"code": "resource_kind_mismatch", "message": "Выбранный ресурс не подходит для этого протокола"})
                if profile.link == "serial":
                    reader["port"] = descriptor.get("path")
                elif profile.link == "can":
                    reader["can_interface"] = descriptor.get("name")
                elif profile.link == "gpio":
                    reader["gpio_chip"] = descriptor.get("path") or descriptor.get("name")
                leases = repo.list_resource_leases()
                owner = leases.get(str(descriptor["resource_id"]))
                if owner and owner != str(payload.vm_id or ""):
                    owner_vm = repo.get_vm(owner) or {}
                    return {
                        "ok": False,
                        "quality": "bad",
                        "last_error": f"resource leased by {owner}",
                        "diagnosis": {
                            "code": "busy",
                            "title": "Устройство занято",
                            "detail": f"Сейчас его держит ВМ «{owner_vm.get('name') or owner}». Остановите её или выберите другое устройство.",
                            "link": "down",
                            "cause": "port",
                            "can_read_alerts": False,
                        },
                        "analog": [],
                        "discrete": [],
                        "alerts": [],
                        "active_alerts": [],
                        "device": {"resource_id": descriptor["resource_id"], "path": descriptor.get("path"), "leased_by": owner},
                    }
            if profile.link == "serial" and not str(reader.get("port") or "").strip():
                raise HTTPException(422, detail={"code": "read_resource_required", "message": f"Выберите serial-порт или нажмите «{profile.scan_label}»"})
            if profile.link == "can" and not str(reader.get("can_interface") or "").strip():
                raise HTTPException(422, detail={"code": "read_resource_required", "message": f"Выберите CAN-интерфейс или нажмите «{profile.scan_label}»"})
        elif profile.link == "network" and not str(reader.get("host") or "").strip():
            raise HTTPException(422, detail={"code": "tcp_endpoint_required", "message": "Укажите IP или hostname прибора"})
        result = await asyncio.to_thread(run_probe, protocol=payload.protocol.value, reader=reader, map_document=MapDocument(**document_payload))
        if descriptor:
            result["device"] = {**(result.get("device") or {}), "resource_id": descriptor["resource_id"], "name": descriptor.get("name")}
        repo.record_audit(int(account["id"]), "vm.probe", payload.vm_id, {"protocol": payload.protocol.value, "ok": result.get("ok"), "code": (result.get("diagnosis") or {}).get("code")})
        return result

    @app.get("/api/v1/vms/{vm_id}")
    async def get_vm(vm_id: str, account=Depends(user)):
        vm = repo.get_vm(vm_id)
        if vm is None:
            raise HTTPException(404, detail={"code": "not_found", "message": "VM not found"})
        if docker_manager.client is not None and vm.get("container_id"):
            try:
                state = await asyncio.to_thread(docker_manager.inspect, vm)
                values: dict[str, Any] = {"container_id": state["container_id"]}
                if state.get("lifecycle"):
                    values["lifecycle"] = state["lifecycle"]
                if state.get("error"):
                    values["last_error"] = state["error"]
                vm = repo.update_vm(vm_id, values) or vm
            except Exception:
                pass
        return vm

    @app.patch("/api/v1/vms/{vm_id}", dependencies=[Depends(csrf_protect)])
    async def patch_vm(vm_id: str, payload: VmPatchRequest, account=Depends(admin)):
        current_vm = repo.get_vm(vm_id)
        if current_vm is None:
            raise HTTPException(404, detail={"code": "not_found", "message": "VM not found"})
        values = payload.model_dump(exclude_none=True)
        gpio_pins = values.pop("gpio_pins", None)
        if gpio_pins is not None and current_vm.get("protocol") == VmProtocol.GPIO.value:
            try:
                values["map_version"] = publish_gpio_pins(repo, gpio_pins, current_version=str(current_vm.get("map_version") or ""))
            except ValueError as exc:
                raise HTTPException(422, detail={"code": "invalid_gpio_pins", "message": str(exc)}) from exc
        if "resources" in values and "read_resources" not in values:
            values["read_resources"] = values.pop("resources")
        values.pop("resources", None)
        if "read_resources" in values:
            values["read_resources"] = _bind_protocol_read_resources(
                repo, current_vm["protocol"], values["read_resources"], int(account["id"]), exclude_vm_id=vm_id
            )
        elif not connection_profile(current_vm["protocol"]).requires_resource:
            values["read_resources"] = []
        if "map_version" in values and repo.map_by_version(values["map_version"], current_vm["protocol"] if current_vm else None) is None:
            raise HTTPException(422, detail={"code": "map_not_found", "message": "Map version not found"})
        if "config" in values or "storage_resource_id" in payload.model_dump(exclude_none=True):
            raw_config = current_vm.get("config", {})
            if "config" in values:
                incoming_config = values.get("config") or {}
                raw_config = _deep_merge(raw_config, incoming_config)
            try:
                runtime_config = normalize_runtime_config(raw_config, protocol=current_vm["protocol"])
            except ValidationError as exc:
                raise HTTPException(422, detail={"code": "invalid_vm_config", "message": "Invalid VM reader/storage configuration", "details": exc.errors()}) from exc
            requested_storage = payload.storage_resource_id or runtime_config["storage"]["target_resource_id"]
            storage_id = _approved_storage_resource(repo, requested_storage)
            runtime_config["storage"]["target_resource_id"] = storage_id
            values["config"] = runtime_config
            values["storage_resource_id"] = storage_id
        candidate_resources = values.get("read_resources", current_vm.get("read_resources", current_vm.get("resources", [])))
        try:
            candidate_config = normalize_runtime_config(values.get("config", current_vm.get("config", {})), protocol=current_vm["protocol"])
        except ValidationError as exc:
            raise HTTPException(422, detail={"code": "invalid_vm_config", "message": "Invalid VM reader/storage configuration", "details": exc.errors()}) from exc
        _validate_reader_allowlist(repo, current_vm["protocol"], candidate_config, candidate_resources)
        if "read_resources" in values or "config" in payload.model_dump(exclude_none=True):
            values["config"] = candidate_config
        # If a running VM is edited, update the physical-resource lease before
        # the worker receives its apply-map command.  ``acquire_resource_leases``
        # replaces the complete set atomically, releasing resources removed
        # from the configuration and reserving newly selected ones.
        running_before_update = current_vm.get("desired_state") == "running" or current_vm.get("lifecycle") in {
            VmLifecycle.STARTING.value,
            VmLifecycle.RUNNING.value,
            VmLifecycle.STOPPING.value,
        }
        if running_before_update and "read_resources" in values:
            conflicts = repo.acquire_resource_leases(vm_id, _resource_ids(values["read_resources"]))
            if conflicts:
                return _problem("resource_conflict", "Resource is already leased by another running VM", 409, conflicts)
        updated = repo.update_vm(vm_id, values)
        if updated and (updated.get("desired_state") == "running" or updated.get("lifecycle") in {
            VmLifecycle.STARTING.value,
            VmLifecycle.RUNNING.value,
        }):
            old_devices = DockerManager.device_mappings(current_vm)
            new_devices = DockerManager.device_mappings(updated)
            if old_devices != new_devices:
                token = app.state.worker_tokens.setdefault(vm_id, secrets.token_urlsafe(32))
                updated = _replace_worker_container(updated, token)
                docker_manager.start(updated)
                updated = repo.update_vm(
                    vm_id,
                    {"lifecycle": VmLifecycle.RUNNING.value, "desired_state": "running", "last_error": None},
                ) or updated
            elif any(key in values for key in {"config", "map_version", "read_resources", "storage_resource_id"}):
                app.state.worker_commands.setdefault(vm_id, []).append(
                    VmCommand(
                        vm_id=UUID(vm_id),
                        action="apply_map",
                        config_revision=updated["config_revision"],
                        map_version=updated["map_version"],
                    ).model_dump(mode="json")
                )
        repo.record_audit(int(account["id"]), "vm.update", vm_id, {"fields": sorted(values)})
        return updated

    @app.delete("/api/v1/vms/{vm_id}", dependencies=[Depends(csrf_protect)])
    async def delete_vm(vm_id: str, account=Depends(admin)):
        vm = repo.get_vm(vm_id)
        if vm is None:
            raise HTTPException(404, detail={"code": "not_found", "message": "VM not found"})
        try:
            if docker_manager.client is not None:
                docker_manager.remove(vm)
            elif vm.get("container_id"):
                raise DockerUnavailable("Docker runtime unavailable")
        except DockerUnavailable:
            repo.release_resource_leases(vm_id)
            return _problem("docker_unavailable", "Docker runtime unavailable", 503)
        except Exception as exc:
            if not DockerManager.is_not_found(exc):
                repo.release_resource_leases(vm_id)
                raise
        app.state.worker_tokens.pop(vm_id, None)
        app.state.worker_commands.pop(vm_id, None)
        app.state.log_seen.pop(vm_id, None)
        app.state.vm_alerts.pop(vm_id, None)
        app.state.ingest_pending.pop(vm_id, None)
        for key in [item for item in list(app.state.storage_stores) if str(item).endswith(f"|{vm_id}")]:
            store_item = app.state.storage_stores.pop(key, None)
            if store_item is not None:
                store_item.discard_vm(vm_id)
        app.state.store.discard_vm(vm_id)
        try:
            deleted_paths = purge_vm_directories(vm_id, _vm_storage_roots(vm, repo, cfg), extra_subdirs=_vm_storage_subdirs(vm))
        except (OSError, ValueError) as exc:
            repo.release_resource_leases(vm_id)
            raise HTTPException(500, detail={"code": "vm_files_delete_failed", "message": str(exc)}) from exc
        repo.release_resource_leases(vm_id)
        repo.delete_vm(vm_id)
        bus.forget_vm(vm_id)
        scada_image = getattr(app.state, "scada_image", None)
        if scada_image is not None:
            scada_image.drop(vm_id)
        repo.record_audit(int(account["id"]), "vm.delete", vm_id, {"deleted_paths": deleted_paths})
        return {"ok": True, "deleted_paths": deleted_paths}

    async def _record_operator_event(vm: dict[str, Any], action: str, *, error: str | None = None) -> None:
        label = OPERATOR_LOG_LABELS.get(action, action)
        vm_id = str(vm["id"])
        if error:
            await bus.publish_log(vm_id, f"Оператор: {label} — ошибка: {error}", level="error")
        else:
            await bus.publish_log(vm_id, f"Оператор: {label}")
        health = "unhealthy" if error or vm.get("lifecycle") == VmLifecycle.FAILED.value else "unknown"
        await bus.publish_status(_status_from_vm(vm, health=health))

    async def vm_action(vm_id: str, action: str, account):
        vm = repo.get_vm(vm_id)
        if vm is None:
            raise HTTPException(404, detail={"code": "not_found", "message": "VM not found"})
        try:
            if action in {"stop", "restart"}:
                await app.state.close_vm_alarms(vm_id)
            if action in {"start", "restart"}:
                read_resources = vm.get("read_resources", vm.get("resources", [])) or []
                ids = _resource_ids(read_resources)
                conflicts = repo.resource_conflicts(ids, exclude_vm_id=vm_id)
                if conflicts:
                    return _problem(
                        "resource_conflict",
                        "Resource is already leased by another running VM",
                        409,
                        conflicts,
                    )
                conflicts = repo.acquire_resource_leases(vm_id, ids)
                if conflicts:
                    return _problem("resource_conflict", "Resource is already leased by another running VM", 409, conflicts)
            token = app.state.worker_tokens.setdefault(vm_id, secrets.token_urlsafe(32))
            inspected: dict[str, Any] | None = None
            if vm.get("container_id"):
                try:
                    inspected = docker_manager.inspect(vm)
                except Exception as exc:
                    if DockerManager.is_not_found(exc):
                        repo.release_resource_leases(vm_id)
                        vm = repo.update_vm(vm_id, {"container_id": None, "lifecycle": VmLifecycle.PENDING.value, "last_error": None}) or vm
                    else:
                        raise
            if action == "stop" and not vm.get("container_id"):
                repo.update_vm(vm_id, {"desired_state": "stopped", "lifecycle": VmLifecycle.STOPPED.value})
                repo.release_resource_leases(vm_id)
                vm = repo.get_vm(vm_id) or vm
                repo.record_audit(int(account["id"]), f"vm.{action}", vm_id, {"config_revision": vm.get("config_revision")})
                await _record_operator_event(vm, action)
                return vm
            if action == "start" and inspected and inspected.get("lifecycle") == VmLifecycle.RUNNING.value:
                vm = repo.update_vm(vm_id, {"desired_state": "running", "lifecycle": VmLifecycle.RUNNING.value, "last_error": None}) or vm
                repo.record_audit(int(account["id"]), f"vm.{action}", vm_id, {"config_revision": vm.get("config_revision")})
                await _record_operator_event(vm, action)
                return vm
            if action in {"start", "restart"}:
                vm = _replace_worker_container(vm, token)
                repo.update_vm(vm_id, {"lifecycle": VmLifecycle.STARTING.value, "desired_state": "running"})
                docker_manager.start(vm)
                vm = repo.update_vm(vm_id, {"lifecycle": VmLifecycle.RUNNING.value, "last_error": None}) or vm
            elif action == "stop":
                if inspected and inspected.get("lifecycle") in {VmLifecycle.CREATED.value, VmLifecycle.STOPPED.value}:
                    repo.update_vm(vm_id, {"lifecycle": VmLifecycle.STOPPED.value, "desired_state": "stopped"})
                    repo.release_resource_leases(vm_id)
                    vm = repo.get_vm(vm_id) or vm
                    repo.record_audit(int(account["id"]), f"vm.{action}", vm_id, {"config_revision": vm.get("config_revision")})
                    await _record_operator_event(vm, action)
                    return vm
                repo.update_vm(vm_id, {"lifecycle": VmLifecycle.STOPPING.value, "desired_state": "stopped"})
                docker_manager.stop(vm)
                vm = repo.update_vm(vm_id, {"lifecycle": VmLifecycle.STOPPED.value}) or vm
                repo.release_resource_leases(vm_id)
            repo.record_audit(int(account["id"]), f"vm.{action}", vm_id, {"config_revision": vm.get("config_revision")})
            await _record_operator_event(vm, action)
            return vm
        except DockerUnavailable as exc:
            repo.release_resource_leases(vm_id)
            failed = repo.update_vm(vm_id, {"lifecycle": VmLifecycle.FAILED.value, "last_error": str(exc)}) or vm
            await _record_operator_event(failed, action, error=str(exc))
            return _problem("docker_unavailable", str(exc), 503)
        except Exception as exc:
            repo.release_resource_leases(vm_id)
            failed = repo.update_vm(vm_id, {"lifecycle": VmLifecycle.FAILED.value, "last_error": str(exc)}) or vm
            await _record_operator_event(failed, action, error=str(exc))
            return _problem("vm_action_failed", str(exc), 502)

    @app.post("/api/v1/vms/{vm_id}/start", dependencies=[Depends(csrf_protect)])
    async def start_vm(vm_id: str, account=Depends(admin)):
        return await vm_action(vm_id, "start", account)

    @app.post("/api/v1/vms/{vm_id}/stop", dependencies=[Depends(csrf_protect)])
    async def stop_vm(vm_id: str, account=Depends(admin)):
        return await vm_action(vm_id, "stop", account)

    @app.post("/api/v1/vms/{vm_id}/restart", dependencies=[Depends(csrf_protect)])
    async def restart_vm(vm_id: str, account=Depends(admin)):
        return await vm_action(vm_id, "restart", account)

    @app.post("/api/v1/vms/{vm_id}/apply-map", dependencies=[Depends(csrf_protect)])
    async def apply_map(vm_id: str, account=Depends(admin)):
        vm = repo.get_vm(vm_id)
        if vm is None:
            raise HTTPException(404, detail={"code": "not_found", "message": "VM not found"})
        if repo.map_by_version(vm["map_version"], vm["protocol"]) is None:
            raise HTTPException(422, detail={"code": "map_not_found", "message": "Map version not found"})
        command = VmCommand(vm_id=UUID(vm_id), action="apply_map", config_revision=vm["config_revision"], map_version=vm["map_version"])
        app.state.worker_commands.setdefault(vm_id, []).append(command.model_dump(mode="json"))
        repo.record_audit(int(account["id"]), "vm.apply_map", vm_id, {"map_version": vm["map_version"]})
        await bus.publish_log(vm_id, f"Оператор применил карту {vm['map_version']}")
        return {"ok": True, "vm_id": vm_id, "map_version": vm["map_version"], "config_revision": vm["config_revision"]}

    @app.post("/api/v1/maps", dependencies=[Depends(csrf_protect)])
    async def save_map(payload: MapUploadRequest, account=Depends(admin)):
        return _publish_map_document(payload.document, protocol=payload.protocol, preset_id=payload.preset_id, version=payload.version, account=account)

    @app.post("/api/v1/maps/upload", dependencies=[Depends(csrf_protect)])
    async def upload_map(protocol: VmProtocol = Form(...), version: str = Form(...), preset_id: str | None = Form(None), file: UploadFile = File(...), account=Depends(admin)):
        filename = file.filename or ""
        if file.content_type not in {"application/json", "text/json", None} and not filename.lower().endswith(".json"):
            raise HTTPException(415, detail={"code": "invalid_map_type", "message": "Only JSON map files are supported"})
        try:
            payload = json.loads((await file.read()).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HTTPException(422, detail={"code": "invalid_map", "message": str(exc)}) from exc
        return _publish_map_document(payload, protocol=protocol, preset_id=preset_id, version=version, account=account)

    @app.get("/api/v1/maps")
    async def list_maps(account=Depends(user)):
        return {"items": repo.list_maps()}

    @app.get("/api/v1/maps/{version}")
    async def get_map(version: str, protocol: str | None = None, account=Depends(user)):
        record = repo.map_record(version, protocol)
        if record is None:
            raise HTTPException(404, detail={"code": "map_not_found", "message": "Map version not found"})
        return record

    @app.delete("/api/v1/maps/{version}", dependencies=[Depends(csrf_protect)])
    async def delete_map(version: str, protocol: str = Query(..., min_length=1), account=Depends(admin)):
        record = repo.map_record(version, protocol)
        if record is None:
            raise HTTPException(404, detail={"code": "map_not_found", "message": "Map version not found"})
        used = repo.vms_using_map(version, protocol)
        if used:
            names = ", ".join(item["name"] for item in used)
            return _problem(
                "map_in_use",
                f"Карту нельзя удалить: она назначена ВМ {names}",
                409,
                [item["id"] for item in used],
            )
        repo.delete_map(version, protocol)
        repo.record_audit(int(account["id"]), "map.delete", version, {"protocol": protocol, "checksum": record.get("checksum")})
        return {"ok": True, "version": version, "protocol": protocol}

    @app.get("/api/v1/users")
    async def list_users(account=Depends(admin)):
        return {"items": repo.list_users()}

    @app.post("/api/v1/users", dependencies=[Depends(csrf_protect)])
    async def create_user_account(payload: UserCreateRequest, account=Depends(admin)):
        try:
            created = repo.create_user(payload.username.strip(), payload.password, payload.role)
            repo.record_audit(int(account["id"]), "user.create", str(created["id"]), {"role": created["role"]})
            return created
        except Exception as exc:
            if isinstance(exc, ValueError) and str(exc) == "invalid role":
                raise HTTPException(422, detail={"code": "invalid_role", "message": "Role must be admin or operator"}) from exc
            return _problem("user_create_failed", str(exc), 409)

    @app.patch("/api/v1/users/{user_id}", dependencies=[Depends(csrf_protect)])
    async def update_user_account(user_id: int, payload: UserPatchRequest, account=Depends(admin)):
        values = payload.model_dump(exclude_unset=True)
        target = next((item for item in repo.list_users() if int(item["id"]) == user_id), None)
        if target is None:
            raise HTTPException(404, detail={"code": "user_not_found", "message": "Пользователь не найден"})
        next_role = values.get("role", target["role"])
        next_disabled = values.get("disabled", bool(target["disabled"]))
        if user_id == int(account["id"]) and (next_disabled or next_role != "admin"):
            raise HTTPException(409, detail={"code": "self_lockout", "message": "Нельзя отключить или понизить собственную учетную запись"})
        if target["role"] == "admin" and not target["disabled"] and (next_role != "admin" or next_disabled):
            active_admins = [item for item in repo.list_users() if item["role"] == "admin" and not item["disabled"]]
            if len(active_admins) <= 1:
                raise HTTPException(409, detail={"code": "last_admin", "message": "Нельзя отключить последнего администратора"})
        try:
            updated = repo.update_user(user_id, **values)
        except ValueError as exc:
            raise HTTPException(422, detail={"code": "invalid_role", "message": str(exc)}) from exc
        repo.record_audit(int(account["id"]), "user.update", str(user_id), {key: value for key, value in values.items() if key != "password"} | ({"password_reset": True} if values.get("password") else {}))
        return updated

    @app.get("/api/v1/network")
    async def get_network_settings(account=Depends(admin)):
        try:
            return await asyncio.to_thread(network_status)
        except NetworkConfigError as exc:
            raise HTTPException(503, detail={"code": "network_unavailable", "message": str(exc)}) from exc

    @app.put("/api/v1/network", dependencies=[Depends(csrf_protect)])
    async def put_network_settings(payload: NetworkSettingsRequest, account=Depends(admin)):
        try:
            result = await asyncio.to_thread(apply_network, payload.model_dump())
        except NetworkConfigError as exc:
            raise HTTPException(422, detail={"code": "network_settings_failed", "message": str(exc)}) from exc
        repo.record_audit(int(account["id"]), "network.configure", None, {"ethernet_dhcp": bool(payload.ethernet.get("dhcp")), "wifi_enabled": bool(payload.wifi.get("enabled")), "wifi_ssid": payload.wifi.get("ssid")})
        return result

    @app.get("/api/v1/vms/{vm_id}/logs")
    async def vm_logs(vm_id: str, tail: int = Query(default=2000, ge=1, le=5000), account=Depends(user)):
        vm = repo.get_vm(vm_id)
        if vm is None:
            raise HTTPException(404, detail={"code": "not_found", "message": "VM not found"})
        journal = _compose_vm_journal(repo, bus, docker_manager, vm, tail=tail)
        return {"vm_id": vm_id, "tail": tail, **journal}

    @app.get("/api/v1/vms/{vm_id}/reading")
    async def vm_reading(vm_id: str, account=Depends(user)):
        vm = repo.get_vm(vm_id)
        if vm is None:
            raise HTTPException(404, detail={"code": "not_found", "message": "VM not found"})
        sample = bus.latest_tags(vm_id)
        if sample is not None and getattr(sample.quality, "value", sample.quality) == Quality.BAD.value:
            live = bus.latest_good_tags(vm_id)
        else:
            live = sample
        tags = dict(live.tags) if live is not None else {}
        analog_values = dict(live.analog) if live is not None else {}
        discrete_values = dict(live.discrete) if live is not None else {}
        alert_names = list(live.alerts) if live is not None else []
        map_record = repo.map_record(vm["map_version"], vm["protocol"])
        document = (map_record or {}).get("document") if isinstance(map_record, dict) else {}
        analog_rows: list[dict[str, Any]] = []
        discrete_rows: list[dict[str, Any]] = []
        alert_catalog: list[dict[str, Any]] = []
        fields = []
        quality = str(getattr(sample, "quality", "") or "") if sample is not None else None
        use_tag_fallback = quality != Quality.BAD.value
        for field in (document or {}).get("fields") or []:
            if not isinstance(field, dict) or not field.get("name"):
                continue
            if field.get("system") or field.get("is_system") or field.get("internal"):
                continue
            name = str(field["name"])
            label = field_label(field, name)
            channel = field_channel(field)
            if channel == "analog":
                value = analog_values[name] if name in analog_values else (tags.get(name) if use_tag_fallback else None)
            elif channel == "discrete":
                if name in discrete_values:
                    value = discrete_values[name]
                elif use_tag_fallback:
                    value = bool(tags.get(name))
                else:
                    value = None
            else:
                value = tags.get(name) if use_tag_fallback else None
            row = {
                "name": name,
                "label": label,
                "kind": channel,
                "type": field.get("type"),
                "source": field.get("source"),
                "address": field.get("address"),
                "value": value,
            }
            fields.append(row)
            if channel == "analog":
                analog_rows.append(row)
            elif channel == "discrete":
                discrete_rows.append(row)
            else:
                labels = _normalize_bit_labels(field.get("bits", field.get("bit_labels")))
                active = {str(item) for item in alert_names}
                if labels:
                    for bit, alarm_name in labels.items():
                        text = str(alarm_name)
                        if text not in active:
                            continue
                        alert_catalog.append({"name": text, "bit": str(bit), "active": True, "source": name})
                elif isinstance(value, list):
                    for item in value or []:
                        text = str(item).strip()
                        if text:
                            alert_catalog.append({"name": text, "bit": None, "active": True, "source": name})
        seen_alerts = {item["name"] for item in alert_catalog}
        for name in alert_names:
            if name not in seen_alerts:
                alert_catalog.append({"name": name, "bit": None, "active": True, "source": "active_alarms"})
        captured_at = None
        if sample is not None:
            captured_at = sample.captured_at.isoformat() if hasattr(sample.captured_at, "isoformat") else str(sample.captured_at)
        diagnosis = diagnose_read(
            quality=quality,
            last_error=vm.get("last_error"),
            alerts=alert_names,
            has_sample=sample is not None,
        )
        return {
            "vm_id": vm_id,
            "lifecycle": vm.get("lifecycle"),
            "last_error": vm.get("last_error"),
            "map_version": vm.get("map_version"),
            "captured_at": captured_at,
            "quality": quality,
            "tags": tags,
            "fields": fields,
            "analog": analog_rows,
            "discrete": discrete_rows,
            "alerts": alert_catalog,
            "active_alerts": alert_names,
            "alerts_stale": bool(
                sample is not None
                and quality == Quality.BAD.value
                and live is not None
            ),
            "diagnosis": diagnosis,
            "connection": vm_link_status(vm, sample),
        }

    @app.get("/api/v1/resources")
    async def resources(
        kind: str | None = None,
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=0, ge=0, le=500),
        account=Depends(admin),
    ):
        items = repo.list_resources()
        if kind:
            items = [item for item in items if item.get("kind") == kind]
        if page_size <= 0:
            return {"items": items, "page": 1, "total_pages": 1, "total_rows": len(items), "page_size": len(items) or 0}
        sliced, meta = _page_items(items, page, page_size)
        return {"items": sliced, "page": meta["page"], "total_pages": meta["total_pages"], "total_rows": meta["total_rows"], "page_size": meta["page_size"]}

    @app.get("/api/v1/resources/candidates")
    async def resource_candidates(protocol: str | None = None, account=Depends(admin)):
        grouped = _candidates_payload(repo)
        items = grouped.get(str(protocol or ""), None)
        return {"items": items if items is not None else [row for rows in grouped.values() for row in rows], "candidates": grouped}

    @app.post("/api/v1/resources/scan", dependencies=[Depends(csrf_protect)])
    async def scan_resources(network: bool = Query(default=False), account=Depends(admin)):
        items = repo.upsert_resources(_discover_resources(cfg.data_root, repo))
        repo.approve_resource("storage:data", None)
        summary = discovery_summary(items)
        repo.record_audit(int(account["id"]), "resources.scan", None, {"count": len(items), "summary": summary, "network": False})
        return {"items": items, "summary": summary, "candidates": _candidates_payload(repo)}

    @app.post("/api/v1/resources/{resource_id:path}/approve", dependencies=[Depends(csrf_protect)])
    async def approve_resource(resource_id: str, account=Depends(admin)):
        if not repo.approve_resource(resource_id, int(account["id"])):
            raise HTTPException(404, detail={"code": "not_found", "message": "Resource not found"})
        repo.record_audit(int(account["id"]), "resource.approve", resource_id)
        return {"ok": True, "resource_id": resource_id}

    def _storage_choices() -> list[dict[str, Any]]:
        return [
            {"resource_id": item["resource_id"], "name": item.get("name") or item["resource_id"], "path": item.get("path") or ""}
            for item in repo.list_resources()
            if item.get("kind") == ResourceKind.STORAGE.value and item.get("approved") and item.get("available") and item.get("path")
        ]

    usage_cache: dict[str, Any] = {"at": 0.0, "dir": "", "value": {"used_bytes": 0, "motion_bytes": 0}}

    def _storage_usage(root: Path, *, scan: bool = True) -> dict[str, int]:
        now = time.monotonic()
        key = str(root)
        fresh = usage_cache["dir"] == key and now - float(usage_cache["at"]) < 120
        if fresh or not scan:
            if usage_cache["dir"] == key:
                return usage_cache["value"]
            return {"used_bytes": 0, "motion_bytes": 0}
        value = measure_video_storage(root) if root.is_dir() else {"used_bytes": 0, "motion_bytes": 0}
        usage_cache["at"] = now
        usage_cache["dir"] = key
        usage_cache["value"] = value
        return value

    def _camera_payload(include_usage: bool = True) -> dict[str, Any]:
        config = VideoConfig.model_validate(repo.camera_document())
        try:
            storage_dir = _video_output_dir(repo, cfg, config)
        except HTTPException:
            storage_dir = str(cfg.data_root / config.video_subdir)
        usage = _storage_usage(Path(storage_dir), scan=include_usage)
        return {
            "config": config.model_dump(mode="json"),
            "storage_dir": storage_dir,
            "storage_resources": _storage_choices(),
            "storage_usage": {
                "used_bytes": usage["used_bytes"],
                "motion_bytes": usage["motion_bytes"],
                "quota_bytes": int(config.motion_quota_gb) * 1024 * 1024 * 1024,
            },
            "estimates": config_estimates(config),
            "status": repo.camera_status(),
            "episodes": repo.list_episodes(),
        }

    def _require_camera_id(camera_id: str) -> str:
        if not _CAMERA_ID.fullmatch(camera_id):
            raise HTTPException(404, detail={"code": "not_found", "message": "Камера не найдена"})
        return camera_id

    def _live_previews() -> list[dict[str, Any]]:
        now = time.monotonic()
        items: list[dict[str, Any]] = []
        for camera_id, item in list(app.state.video_previews.items()):
            if float(item.get("until") or 0) <= now:
                app.state.video_previews.pop(camera_id, None)
                continue
            camera = item.get("camera")
            if isinstance(camera, dict):
                items.append(camera)
        return items

    def _scada_auth(request: Request) -> None:
        expected = os.getenv("BB_SCADA_TOKEN", "")
        supplied = request.headers.get("x-scada-token", "")
        if not expected or not supplied or not secrets.compare_digest(supplied, expected):
            raise HTTPException(401, detail={"code": "scada_unauthorized", "message": "Invalid SCADA token"})

    @app.get("/api/v1/internal/scada/image")
    async def scada_image(request: Request):
        """Raw register image for the Modbus TCP proxy. Not parsed tags."""
        _scada_auth(request)
        live_ids = {str(vm["id"]) for vm in repo.list_vms()}
        image = getattr(app.state, "scada_image", None)
        if image is None:
            return {"devices": [], "conflicts": []}
        return image.snapshot(live_ids)

    def _video_auth(request: Request) -> None:
        expected = os.getenv("BB_VIDEO_TOKEN", "")
        supplied = request.headers.get("x-video-token", "")
        if not expected or not supplied or not secrets.compare_digest(supplied, expected):
            raise HTTPException(401, detail={"code": "video_unauthorized", "message": "Invalid video token"})

    @app.get("/api/v1/cameras")
    async def get_cameras(usage: bool = Query(default=False), account=Depends(admin)):
        if usage:
            return await asyncio.to_thread(_camera_payload, True)
        return _camera_payload(False)

    @app.put("/api/v1/cameras", dependencies=[Depends(csrf_protect)])
    async def put_cameras(payload: VideoConfig, account=Depends(admin)):
        _approved_storage_resource(repo, payload.storage_resource_id)
        repo.save_camera_document(payload.model_dump(mode="json"))
        repo.record_audit(int(account["id"]), "cameras.update", None, {"count": len(payload.cameras)})
        return _camera_payload()

    @app.post("/api/v1/cameras/{camera_id}/episodes", dependencies=[Depends(csrf_protect)])
    async def start_camera_episode(camera_id: str, account=Depends(admin)):
        _require_camera_id(camera_id)
        config = VideoConfig.model_validate(repo.camera_document())
        camera = next((item for item in config.cameras if item.id == camera_id), None)
        if camera is None:
            raise HTTPException(404, detail={"code": "not_found", "message": "Камера не найдена"})
        if not camera.enabled or not camera.url:
            raise HTTPException(409, detail={"code": "camera_not_ready", "message": "Включите камеру и укажите RTSP URL"})
        if any(item["camera_id"] == camera_id for item in repo.open_episodes()):
            raise HTTPException(409, detail={"code": "episode_busy", "message": "Эпизод этой камеры уже идёт"})
        episode = repo.enqueue_episode(camera_id)
        repo.append_camera_logs([{"camera_id": camera_id, "level": "info", "source": "hub", "line": "Запись начата. Причина: ручной старт."}])
        repo.record_audit(int(account["id"]), "video.episode.start", camera_id, {"id": episode["id"]})
        return episode

    @app.post("/api/v1/cameras/{camera_id}/preview", dependencies=[Depends(csrf_protect)])
    async def camera_preview(camera_id: str, payload: PreviewBody, account=Depends(admin)):
        _require_camera_id(camera_id)
        if not payload.active:
            app.state.video_previews.pop(camera_id, None)
            return {"ok": True, "active": False}
        if not payload.camera:
            raise HTTPException(422, detail={"code": "preview_camera_required", "message": "Нужны настройки камеры для просмотра"})
        try:
            camera = CameraSettings.model_validate(payload.camera)
        except ValidationError as exc:
            raise HTTPException(422, detail={"code": "invalid_camera", "message": _exc_message(exc)}) from exc
        if camera.id != camera_id:
            raise HTTPException(422, detail={"code": "camera_id_mismatch", "message": "Идентификатор камеры не совпадает"})
        if not camera.url:
            raise HTTPException(422, detail={"code": "camera_url_required", "message": "Укажите RTSP URL"})
        app.state.video_previews[camera_id] = {"until": time.monotonic() + 12, "camera": camera.model_dump(mode="json")}
        return {"ok": True, "active": True}

    @app.get("/api/v1/cameras/{camera_id}/preview.jpg")
    async def camera_preview_image(camera_id: str, account=Depends(admin)):
        _require_camera_id(camera_id)
        root = (cfg.data_root / "video" / ".preview").resolve()
        path = (root / f"{camera_id}.jpg").resolve()
        if root not in path.parents or not path.is_file():
            raise HTTPException(404, detail={"code": "preview_missing", "message": "Кадр ещё не готов"})
        return Response(content=path.read_bytes(), media_type="image/jpeg", headers={"Cache-Control": "no-store"})

    @app.get("/api/v1/internal/video/config")
    async def video_config(request: Request):
        _video_auth(request)
        config = VideoConfig.model_validate(repo.camera_document())
        return {
            "config": config.model_dump(mode="json"),
            "storage_dir": _video_output_dir(repo, cfg, config),
            "episodes": repo.open_episodes(),
            "previews": _live_previews(),
        }

    @app.get("/api/v1/video/incidents")
    async def video_incidents(
        request: Request,
        vm_id: list[str] | None = Query(default=None),
        limit: int = Query(default=LIST_PAGE_SIZE, ge=1, le=500),
        page: int = Query(default=1, ge=1),
    ):
        current_user(request, repo, cfg)
        selected = _selected_vm_ids(vm_id)
        names = {str(vm["id"]): str(vm["name"]) for vm in repo.list_vms()}
        total = repo.count_incidents(vm_ids=selected)
        meta = _page_meta(total, page, limit)
        items = repo.list_incidents(vm_ids=selected, limit=meta["page_size"], offset=meta["offset"], detail=False)
        for item in items:
            item["vm_name"] = names.get(str(item["vm_id"]), str(item["vm_id"]))
        return {"items": items, "page": meta["page"], "total_pages": meta["total_pages"], "total_rows": meta["total_rows"], "page_size": meta["page_size"]}

    def _emergency_rule_schema(vm_id: str | None = None) -> tuple[set[str], set[str], set[str]]:
        fields = {"active_alarms"}
        list_fields = {"active_alarms", "active_status", "alarms"}
        error_labels: set[str] = set()
        for vm in repo.list_vms():
            source_vm_id = str(vm.get("id"))
            namespace = _rule_source_namespace(source_vm_id)
            fields.add(f"{namespace}.active_alarms")
            list_fields.add(f"{namespace}.active_alarms")
            document = repo.map_by_version(str(vm.get("map_version") or ""), str(vm.get("protocol") or "")) or {}
            for field in document.get("fields", []):
                if not isinstance(field, dict) or not field.get("name"):
                    continue
                name = str(field["name"])
                fields.add(f"{namespace}.{name}")
                if vm_id is None or source_vm_id == vm_id:
                    fields.add(name)
                if field.get("type") in {"bitfield", "alert"}:
                    list_fields.add(f"{namespace}.{name}")
                    if vm_id is None or source_vm_id == vm_id:
                        list_fields.add(name)
                bits = field.get("bits")
                if isinstance(bits, dict):
                    error_labels.update(str(label) for label in bits.values() if label is not None)
        return fields, list_fields, error_labels

    @app.get("/api/v1/emergency-rules")
    async def emergency_rules(request: Request):
        current_user(request, repo, cfg)
        fields, _, _ = _emergency_rule_schema()
        sources = []
        for vm in repo.list_vms():
            vm_id = str(vm["id"])
            document = repo.map_by_version(str(vm.get("map_version") or ""), str(vm.get("protocol") or "")) or {}
            options = [{"key": "active_alarms", "label": "Активные алерты прибора", "type": "list", "labels": []}]
            active_alarm_labels: set[str] = set()
            for field in document.get("fields", []):
                if not isinstance(field, dict) or not field.get("name"):
                    continue
                key = str(field["name"])
                bits = field.get("bits")
                labels = [str(label) for label in bits.values()] if isinstance(bits, dict) else []
                active_alarm_labels.update(labels)
                if key == "active_alarms":
                    continue
                kind = str(field.get("kind") or "")
                raw_type = str(field.get("type") or "")
                field_type = "list" if raw_type in {"bitfield", "alert"} or kind == "alert" else "boolean" if raw_type in {"bool", "gpio"} or kind == "discrete" else "number"
                options.append({
                    "key": key,
                    "label": str(field.get("display_name") or key),
                    "type": field_type,
                    "labels": labels,
                })
            options[0]["labels"] = sorted(active_alarm_labels)
            sources.append({
                "id": vm_id,
                "namespace": _rule_source_namespace(vm_id),
                "name": str(vm.get("name") or vm_id),
                "fields": options,
            })
        return {"items": repo.list_emergency_rules(), "fields": sorted(fields), "sources": sources}

    @app.post("/api/v1/emergency-rules", dependencies=[Depends(csrf_protect)])
    async def emergency_rule_create(payload: EmergencyRuleBody, request: Request, account=Depends(admin)):
        if payload.vm_id is not None and repo.get_vm(payload.vm_id) is None:
            raise HTTPException(422, detail={"code": "vm_not_found", "message": "Выбранная ВМ не найдена"})
        fields, list_fields, error_labels = _emergency_rule_schema(payload.vm_id)
        valid, error = validate_rule_expression(payload.expression, fields, list_fields=list_fields, error_labels=error_labels)
        if not valid:
            raise HTTPException(422, detail={"code": "invalid_rule", "message": error or "Некорректное правило"})
        try:
            item = repo.save_emergency_rule(vm_id=payload.vm_id, name=payload.name.strip(), expression=payload.expression.strip())
        except Exception as exc:
            if "UNIQUE constraint" in str(exc):
                raise HTTPException(409, detail={"code": "duplicate_rule", "message": "Правило с таким названием уже есть"}) from exc
            raise
        repo.record_audit(int(account["id"]), "emergency_rule.create", str(item["id"]), {"name": item["name"]})
        return item

    @app.put("/api/v1/emergency-rules/{rule_id}", dependencies=[Depends(csrf_protect)])
    async def emergency_rule_update(rule_id: int, payload: EmergencyRuleBody, request: Request, account=Depends(admin)):
        if payload.vm_id is not None and repo.get_vm(payload.vm_id) is None:
            raise HTTPException(422, detail={"code": "vm_not_found", "message": "Выбранная ВМ не найдена"})
        fields, list_fields, error_labels = _emergency_rule_schema(payload.vm_id)
        valid, error = validate_rule_expression(payload.expression, fields, list_fields=list_fields, error_labels=error_labels)
        if not valid:
            raise HTTPException(422, detail={"code": "invalid_rule", "message": error or "Некорректное правило"})
        try:
            item = repo.update_emergency_rule(rule_id, vm_id=payload.vm_id, name=payload.name.strip(), expression=payload.expression.strip())
        except Exception as exc:
            if "UNIQUE constraint" in str(exc):
                raise HTTPException(409, detail={"code": "duplicate_rule", "message": "Правило с таким названием уже есть"}) from exc
            raise
        if item is None:
            raise HTTPException(404, detail={"code": "not_found", "message": "Правило не найдено"})
        repo.record_audit(int(account["id"]), "emergency_rule.update", str(rule_id), {"name": item["name"]})
        return item

    @app.delete("/api/v1/emergency-rules/{rule_id}", dependencies=[Depends(csrf_protect)])
    async def emergency_rule_delete(rule_id: int, request: Request, account=Depends(admin)):
        if not repo.delete_emergency_rule(rule_id):
            raise HTTPException(404, detail={"code": "not_found", "message": "Правило не найдено"})
        deleted_at = datetime.now(timezone.utc)
        transitions = await asyncio.to_thread(repo.close_deleted_emergency_rule, rule_id, deleted_at)
        try:
            video_config = VideoConfig.model_validate(await asyncio.to_thread(repo.camera_document))
            for event in transitions:
                await asyncio.to_thread(
                    repo.register_incident_end,
                    event["vm_id"],
                    name=event["name"],
                    kind="emergency",
                    created_at=deleted_at,
                    post_seconds=video_config.incident_post_sec,
                )
        except Exception:
            logger.exception("Failed to close video incident after deleting emergency rule %s", rule_id)
        repo.record_audit(int(account["id"]), "emergency_rule.delete", str(rule_id), {})
        return {"ok": True}

    @app.get("/api/v1/emergency-events")
    async def emergency_events(
        request: Request,
        vm_id: list[str] | None = Query(default=None),
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int = Query(default=LIST_PAGE_SIZE, ge=1, le=1000),
        page: int = Query(default=1, ge=1),
    ):
        current_user(request, repo, cfg)
        selected = _selected_vm_ids(vm_id)
        total = repo.count_emergency_events(selected, date_from=date_from, date_to=date_to)
        meta = _page_meta(total, page, limit)
        items = repo.list_emergency_events(selected, date_from=date_from, date_to=date_to, offset=meta["offset"], limit=meta["page_size"])
        return {"items": items, "page": meta["page"], "total_pages": meta["total_pages"], "total_rows": meta["total_rows"], "page_size": meta["page_size"]}

    @app.get("/api/v1/video/incidents/{incident_id}")
    async def video_incident(incident_id: str, request: Request):
        current_user(request, repo, cfg)
        incident = repo.get_incident(incident_id)
        if incident is None:
            raise HTTPException(404, detail={"code": "not_found", "message": "Инцидент не найден"})
        vm = repo.get_vm(str(incident["vm_id"]))
        incident["vm_name"] = str(vm["name"]) if vm else str(incident["vm_id"])
        return incident

    @app.get("/api/v1/video/incidents/{incident_id}/videos/{episode_id}/{index}")
    async def incident_video(incident_id: str, episode_id: str, index: int, request: Request):
        current_user(request, repo, cfg)
        incident = repo.get_incident(incident_id)
        if incident is None:
            raise HTTPException(404, detail={"code": "not_found", "message": "Инцидент не найден"})
        episode = next((item for item in incident.get("episodes", []) if str(item["id"]) == episode_id), None)
        paths = episode.get("paths", []) if episode else []
        if episode is None or index < 0 or index >= len(paths):
            raise HTTPException(404, detail={"code": "video_missing", "message": "Видеофрагмент не найден"})
        path = _safe_video_path(paths[index], _video_roots())
        if path is None:
            raise HTTPException(404, detail={"code": "video_missing", "message": "Файл недоступен в хранилище"})
        return FileResponse(path, filename=path.name, media_type="application/octet-stream")

    @app.get("/api/v1/video/incidents/{incident_id}/videos/{episode_id}/{index}/play")
    async def incident_video_play(incident_id: str, episode_id: str, index: int, request: Request):
        current_user(request, repo, cfg)
        incident = repo.get_incident(incident_id)
        episode = next((item for item in incident.get("episodes", []) if str(item["id"]) == episode_id), None) if incident else None
        paths = episode.get("paths", []) if episode else []
        if episode is None or index < 0 or index >= len(paths):
            raise HTTPException(404, detail={"code": "video_missing", "message": "Видеофрагмент не найден"})
        path = _safe_video_path(paths[index], _video_roots())
        if path is None:
            raise HTTPException(404, detail={"code": "video_missing", "message": "Файл недоступен в хранилище"})
        if path.suffix.lower() == ".mp4":
            return FileResponse(path, media_type="video/mp4", headers={"Content-Disposition": "inline", "Cache-Control": "private, no-store"})
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise HTTPException(503, detail={"code": "playback_unavailable", "message": "Для воспроизведения Matroska не установлен FFmpeg в Hub"})

        async def stream_mp4():
            process = await asyncio.create_subprocess_exec(
                ffmpeg, "-hide_banner", "-loglevel", "error", "-i", str(path), "-map", "0:v:0", "-an",
                "-c:v", "libx264", "-preset", "ultrafast", "-movflags", "frag_keyframe+empty_moov",
                "-f", "mp4", "pipe:1", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                while chunk := await process.stdout.read(64 * 1024):
                    yield chunk
                await process.wait()
            finally:
                if process.returncode is None:
                    process.terminate()
                    await process.wait()

        return StreamingResponse(stream_mp4(), media_type="video/mp4", headers={"Content-Disposition": "inline", "Cache-Control": "private, no-store"})

    def _recording_root() -> tuple[Path, dict[str, str]]:
        config = VideoConfig.model_validate(repo.camera_document())
        try:
            root = Path(_video_output_dir(repo, cfg, config))
        except HTTPException:
            root = cfg.data_root / config.video_subdir
        return root, {camera.id: camera.name for camera in config.cameras}

    def _incident_labels(relative: str) -> dict[str, str]:
        if relative != "incidents" and not relative.startswith("incidents/"):
            return {}
        labels: dict[str, str] = {}
        names = {str(vm["id"]): str(vm["name"]) for vm in repo.list_vms()}
        for item in repo.list_incidents(limit=500, detail=False):
            alerts = item.get("alerts") or []
            alert_name = str(alerts[0].get("name") or "") if alerts else ""
            if not alert_name:
                alert_name = names.get(str(item.get("vm_id") or ""), "")
            labels[str(item["id"])] = incident_folder_label(str(item.get("started_at") or ""), alert_name)
        return labels

    @app.get("/api/v1/video/files")
    async def video_files(
        request: Request,
        path: str = "",
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=0, ge=0, le=500),
    ):
        current_user(request, repo, cfg)
        root, cameras = _recording_root()
        try:
            payload = list_recordings(root, path, page=page, page_size=page_size)
        except RecordingError as exc:
            raise HTTPException(404, detail={"code": "recording_missing", "message": "Папка не найдена"}) from exc
        incidents = _incident_labels(str(payload["path"]))
        annotate_entries(payload["entries"], str(payload["path"]), cameras, incidents)
        payload["crumbs"] = crumbs(str(payload["path"]), cameras, incidents)
        return payload

    @app.get("/api/v1/video/files/download")
    async def video_file_download(request: Request, path: str = ""):
        current_user(request, repo, cfg)
        root, _cameras = _recording_root()
        try:
            file = recording_file(root, path)
        except RecordingError as exc:
            raise HTTPException(404, detail={"code": "recording_missing", "message": "Файл не найден"}) from exc
        return FileResponse(file, filename=file.name, media_type=media_type_for(file))

    @app.post("/api/v1/internal/video/status")
    async def video_status(payload: VideoStatusBody, request: Request):
        _video_auth(request)
        repo.save_camera_status([item.model_dump() for item in payload.items])
        return {"ok": True}

    @app.get("/api/v1/cameras/{camera_id}/logs")
    async def camera_logs(camera_id: str, tail: int = Query(default=500, ge=1, le=2000), account=Depends(admin)):
        _require_camera_id(camera_id)
        return {"camera_id": camera_id, "tail": tail, "entries": repo.list_camera_logs(camera_id, limit=tail)}

    @app.post("/api/v1/internal/video/logs")
    async def video_logs(payload: VideoLogBody, request: Request):
        _video_auth(request)
        items = [item.model_dump() for item in payload.items if item.line.strip()]
        repo.append_camera_logs(items)
        for item in items:
            await bus.publish_log(f"camera:{item['camera_id']}", item["line"], level=item["level"])
        return {"ok": True, "count": len(items)}

    def _consolidate_incident(incident_id: str) -> None:
        """Merge each camera's incident chunks into one file after the incident closes."""
        incident = repo.get_incident(incident_id)
        if incident is None or incident.get("state") != "closed":
            return
        roots = _video_roots()
        grouped: dict[str, list[str]] = {}
        for episode in incident.get("episodes") or []:
            camera_id = str(episode.get("camera_id") or "")
            if not camera_id:
                continue
            raw_paths = episode.get("paths") or ([episode.get("path")] if episode.get("path") else [])
            bucket = grouped.setdefault(camera_id, [])
            for raw in raw_paths:
                text = str(raw or "").strip()
                if text and text not in bucket:
                    bucket.append(text)
        for camera_id, paths in grouped.items():
            files = [path for path in paths if Path(path).is_file()]
            if not files:
                continue
            output = Path(files[0]).parent / f"{camera_id}.mp4"
            if len(files) == 1 and Path(files[0]).resolve() == output.resolve():
                continue
            sources = [path for path in files if Path(path).resolve() != output.resolve()]
            if not sources:
                continue
            staging = output.with_name(f".{camera_id}.merging.mp4")
            try:
                result = merge_camera_segments(sources, staging, roots=roots)
            except ExportError as exc:
                staging.unlink(missing_ok=True)
                repo.append_camera_logs([{
                    "camera_id": camera_id,
                    "level": "error",
                    "source": "hub",
                    "line": f"Не удалось собрать запись инцидента: {exc}",
                }])
                continue
            if result.get("state") != "included" or not staging.is_file():
                staging.unlink(missing_ok=True)
                continue
            try:
                staging.replace(output)
            except OSError as exc:
                staging.unlink(missing_ok=True)
                repo.append_camera_logs([{
                    "camera_id": camera_id,
                    "level": "error",
                    "source": "hub",
                    "line": f"Не удалось собрать запись инцидента: {exc}",
                }])
                continue
            repo.replace_incident_camera_file(incident_id, camera_id, str(output))
            for raw in sources:
                path = Path(raw)
                if path.resolve() != output.resolve():
                    path.unlink(missing_ok=True)
            repo.append_camera_logs([{
                "camera_id": camera_id,
                "level": "info",
                "source": "hub",
                "line": "Запись инцидента собрана в один файл",
            }])

    @app.post("/api/v1/internal/video/episodes")
    async def video_episode_events(payload: EpisodeEventBody, request: Request):
        _video_auth(request)
        changed, closed_ids = repo.apply_episode_events([item.model_dump() for item in payload.items])
        if closed_ids:
            await asyncio.to_thread(lambda: [_consolidate_incident(incident_id) for incident_id in closed_ids])
        for row in changed:
            if row["state"] not in {"finished", "error"}:
                continue
            event = "episode.finished" if row["state"] == "finished" else "episode.error"
            repo.record_audit(None, "video.episode", row["camera_id"], {"event": event, "id": row["id"], "state": row["state"], "path": row["path"]})
        return {"ok": True, "items": changed}

    @app.post("/api/v1/internal/video/motion")
    async def video_motion(payload: MotionEdgeBody, request: Request):
        _video_auth(request)
        config = VideoConfig.model_validate(repo.camera_document())
        pre_seconds = config.incident_pre_sec
        enabled = {camera.id: camera for camera in config.cameras if camera.enabled and camera.motion and camera.url}
        changed: list[dict[str, Any]] = []
        for item in payload.items:
            camera = enabled.get(item.camera_id)
            if camera is None:
                continue
            episode = await asyncio.to_thread(
                repo.apply_motion_edge,
                item.camera_id,
                item.state,
                item.at,
                pre_seconds=pre_seconds,
            )
            if episode is None:
                continue
            changed.append(episode)
            if item.state == "start" and not episode.get("stop_at"):
                opened = episode.get("state") == "queued" and not episode.get("path")
                line = "Запись начата. Причина: движение в кадре." if opened else "Запись продолжается. Причина: движение в кадре."
            else:
                line = "Движения больше нет. Запись закроется после паузы."
            repo.append_camera_logs([{"camera_id": item.camera_id, "level": "info", "source": "motion", "line": line}])
        return {"ok": True, "items": changed}

    def worker_auth(request: Request, vm_id: str) -> dict[str, Any]:
        token = request.headers.get("x-worker-token", "")
        vm = repo.get_vm(vm_id)
        if vm is None:
            raise HTTPException(404, detail={"code": "not_found", "message": "VM not found"})
        expected = app.state.worker_tokens.get(vm_id)
        if not expected and vm.get("container_id"):
            try:
                expected = docker_manager.bootstrap_token(vm)
            except Exception:
                expected = None
            if expected:
                app.state.worker_tokens[vm_id] = expected
        if not token or not expected or not secrets.compare_digest(token, expected):
            raise HTTPException(401, detail={"code": "worker_unauthorized", "message": "Invalid worker token"})
        return vm

    @app.post("/api/v1/internal/workers/register")
    async def worker_register(payload: WorkerRegister, request: Request):
        worker_auth(request, str(payload.vm_id))
        vm = repo.update_vm(str(payload.vm_id), {"lifecycle": VmLifecycle.RUNNING.value}) or repo.get_vm(str(payload.vm_id))
        await bus.publish_status(_status_from_vm(vm))
        return {"ok": True, "config_revision": vm["config_revision"] if vm else payload.config_revision}

    @app.get("/api/v1/internal/workers/{vm_id}/commands")
    async def worker_commands(vm_id: str, request: Request):
        worker_auth(request, vm_id)
        commands = app.state.worker_commands.get(vm_id, [])
        app.state.worker_commands[vm_id] = []
        return {"items": commands}

    @app.get("/api/v1/internal/workers/{vm_id}/config")
    async def worker_config(vm_id: str, request: Request):
        """Return the current reader settings and immutable map to a worker."""
        vm = worker_auth(request, vm_id)
        document = repo.map_by_version(vm["map_version"], vm["protocol"])
        if document is None:
            raise HTTPException(409, detail={"code": "map_not_found", "message": "VM map is not available"})
        return {
            "vm_id": vm_id,
            "protocol": vm["protocol"],
            "config_revision": vm["config_revision"],
            "map_version": vm["map_version"],
            "config": vm.get("config", {}),
            "map": {"requests": document.get("requests", []), "fields": document.get("fields", [])},
        }

    @app.post("/api/v1/internal/workers/heartbeat")
    async def worker_heartbeat(payload: WorkerHeartbeat, request: Request):
        worker_auth(request, str(payload.vm_id))
        current = repo.get_vm(str(payload.vm_id))
        values: dict[str, Any] = {"heartbeat_at": payload.timestamp.isoformat()}
        if current and current.get("lifecycle") in {
            VmLifecycle.PENDING.value,
            VmLifecycle.CREATED.value,
            VmLifecycle.STARTING.value,
            VmLifecycle.UNKNOWN.value,
        }:
            values["lifecycle"] = VmLifecycle.RUNNING.value
        vm = repo.update_vm(str(payload.vm_id), values)
        if vm:
            status = _status_from_vm(vm, health=payload.health, heartbeat_at=payload.timestamp)
            await bus.publish_status(status)
        return {"ok": True}

    @app.post("/api/v1/internal/workers/batches")
    async def worker_batch(batch: RawBatch, request: Request):
        vm = worker_auth(request, str(batch.vm_id))
        try:
            runtime_config = normalize_runtime_config(vm.get("config", {}), protocol=vm.get("protocol"))
            max_pending = int(runtime_config.get("buffer", {}).get("max_queue", cfg.queue_size))
        except (TypeError, ValueError, ValidationError):
            max_pending = cfg.queue_size
        pending_key = str(batch.vm_id)
        if app.state.ingest_pending.get(pending_key, 0) >= max(1, max_pending):
            alarm = AlarmEvent(vm_id=batch.vm_id, severity="critical", code="ingest_backpressure", message="VM ingest queue is full", active=True)
            await bus.publish("alarms", alarm.model_dump(mode="json"))
            await bus.publish_log(pending_key, alarm.message, level="error")
            raise HTTPException(503, detail={"code": "ingest_backpressure", "message": alarm.message})
        try:
            loop = asyncio.get_running_loop()
            future = loop.create_future()
            app.state.ingest_queue.put_nowait((batch, future))
            app.state.ingest_pending[pending_key] = app.state.ingest_pending.get(pending_key, 0) + 1
        except asyncio.QueueFull:
            alarm = AlarmEvent(vm_id=batch.vm_id, severity="critical", code="ingest_backpressure", message="Ingest queue is full", active=True)
            await bus.publish("alarms", alarm.model_dump(mode="json"))
            await bus.publish_log(str(batch.vm_id), alarm.message, level="error")
            raise HTTPException(503, detail={"code": "ingest_backpressure", "message": alarm.message})
        result = await future
        if "error" in result:
            code, message, status_code = result["error"]
            raise HTTPException(status_code, detail={"code": code, "message": message})
        return result

    @app.post("/api/v1/internal/workers/command-ack")
    async def worker_command_ack(payload: WorkerCommandAck, request: Request):
        worker_auth(request, str(payload.vm_id))
        await bus.publish_log(str(payload.vm_id), f"command {payload.command_id}: {'accepted' if payload.accepted else 'rejected'}")
        return {"ok": True}

    @app.post("/api/v1/internal/workers/error")
    async def worker_error(payload: WorkerError, request: Request):
        worker_auth(request, str(payload.vm_id))
        protocol_fault = payload.code in PROTOCOL_ERROR_CODES
        line = payload.message if not protocol_fault else f"Чтение не удалось: {payload.message}"
        await bus.publish_log(str(payload.vm_id), line, level="error")
        values: dict[str, Any] = {"last_error": payload.message}
        if not protocol_fault:
            values["lifecycle"] = VmLifecycle.FAILED.value
        updated = repo.update_vm(str(payload.vm_id), values) or repo.get_vm(str(payload.vm_id))
        if updated:
            await bus.publish_status(_status_from_vm(updated, health="unhealthy"))
        return {"ok": True}

    @app.websocket("/ws/v1/events")
    async def events(websocket: WebSocket):
        account_id: int | None = None
        token = websocket.cookies.get(ACCESS_COOKIE)
        if token:
            try:
                account_id = int(_decode(token, cfg, "access")["sub"])
            except HTTPException:
                account_id = None
        if account_id is None:
            minted = mint_access_from_refresh_token(websocket.cookies.get(REFRESH_COOKIE, ""), repo, cfg)
            if minted:
                try:
                    account_id = int(_decode(minted, cfg, "access")["sub"])
                except HTTPException:
                    account_id = None
        if account_id is None or repo.user_by_id(account_id) is None:
            await websocket.close(code=4401)
            return
        await websocket.accept()
        requested_topics = {topic.strip() for topic in websocket.query_params.get("topics", "").split(",") if topic.strip()}
        snapshot = bus.snapshot(requested_topics or None)
        vm_filter = websocket.query_params.get("vm_id")
        if vm_filter:
            snapshot["vm_status"] = [item for item in snapshot.get("vm_status", []) if item.get("vm_id") == vm_filter]
            snapshot["tags"] = [item for item in snapshot.get("tags", []) if item.get("vm_id") == vm_filter]
            snapshot["tags_good"] = [item for item in snapshot.get("tags_good", []) if item.get("vm_id") == vm_filter]
            snapshot["logs"] = {key: value for key, value in snapshot.get("logs", {}).items() if key == vm_filter}
            snapshot["alarms"] = [item for item in snapshot.get("alarms", []) if item.get("vm_id") == vm_filter]
        raw_cursor = websocket.query_params.get("cursor")
        try:
            cursor = max(0, int(raw_cursor)) if raw_cursor is not None else snapshot["seq"]
        except ValueError:
            cursor = snapshot["seq"]
        queue = await bus.subscribe(after_seq=cursor)
        try:
            await websocket.send_json({"type": "snapshot", "payload": snapshot})
            while True:
                event = await queue.get()
                if requested_topics and event.topic not in requested_topics:
                    continue
                if vm_filter and event.topic != "system" and str(event.payload.get("vm_id", "")) != vm_filter:
                    continue
                await websocket.send_json({"type": "delta", "seq": event.seq, "topic": event.topic, "payload": event.payload})
        except WebSocketDisconnect:
            pass
        finally:
            await bus.unsubscribe(queue)

    def _login_redirect(request: Request) -> RedirectResponse:
        raw = request.url.path
        if request.url.query:
            raw = f"{raw}?{request.url.query}"
        target = safe_next_path(raw)
        if target is None:
            return RedirectResponse("/login", status_code=303)
        return RedirectResponse("/login?next=" + quote(target, safe=""), status_code=303)

    @app.get("/")
    async def root(request: Request):
        try:
            current_user(request, repo, cfg)
        except HTTPException:
            return _login_redirect(request)
        return RedirectResponse("/dashboard", status_code=303)

    @app.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request, next_path: str = Query("", alias="next")):
        destination = safe_next_path(next_path)
        try:
            current_user(request, repo, cfg)
        except HTTPException:
            return templates.TemplateResponse(
                request=request,
                name="login.html",
                context={"error": None, "user": None, "next": destination or ""},
            )
        return RedirectResponse(destination or "/dashboard", status_code=303)

    @app.post("/login", response_class=HTMLResponse)
    async def login_form(
        request: Request,
        username: str = Form(...),
        password: str = Form(...),
        next_path: str = Query("", alias="next"),
    ):
        destination = safe_next_path(next_path)
        account = repo.authenticate(username.strip(), password)
        if account is None:
            return templates.TemplateResponse(
                request=request,
                name="login.html",
                context={"error": "Неверный логин или пароль", "user": None, "next": destination or ""},
                status_code=401,
            )
        access, refresh, _ = issue_tokens(repo, cfg, account)
        out = RedirectResponse(destination or "/dashboard", status_code=303)
        set_auth_cookies(out, access, refresh, secrets.token_urlsafe(24), secure=cfg.cookie_secure, access_ttl=cfg.access_ttl_seconds, refresh_ttl=cfg.refresh_ttl_seconds)
        out.set_cookie("bb_flash", "entered", max_age=120, httponly=False, samesite="lax", secure=cfg.cookie_secure, path="/")
        return out

    def _require_admin_html(request: Request):
        try:
            account = current_user(request, repo, cfg)
            if account["role"] != "admin":
                raise HTTPException(403)
            return account
        except HTTPException as exc:
            if exc.status_code == 401:
                return _login_redirect(request)
            return RedirectResponse("/dashboard", status_code=303)

    def _vms_page_context(account: dict[str, Any], *, selected_vm_id: str = "") -> dict[str, Any]:
        groups = _approved_resource_groups(repo) if account.get("role") == "admin" else {
            "serial_resources": [],
            "tcp_resources": [],
            "can_resources": [],
            "gpio_resources": [],
            "storage_resources": [],
        }
        return {
            "user": account,
            "vms": repo.list_vms(),
            "maps": repo.list_maps() if account.get("role") == "admin" else [],
            "selected_vm_id": selected_vm_id,
            "active_protocol": "simulator",
            "reader": {},
            "storage": {},
            "buffer": {},
            "default_storage_id": _default_storage_id(repo),
            "selected_read_ids": [],
            "current_storage_id": "",
            **groups,
        }

    def _telemetry_stores() -> list[ParquetStore]:
        stores = list(getattr(app.state, "storage_stores", {}).values())
        if all(item is not store for item in stores):
            stores.append(store)
        return stores

    def _telemetry_roots() -> list[Path]:
        return collect_roots(cfg.data_root, repo.list_resources(), repo.list_vms(), [item.root for item in _telemetry_stores()])

    def _source_documents(vms: list[dict[str, Any]] | None = None) -> dict[tuple[str, str], dict[str, Any]]:
        documents: dict[tuple[str, str], dict[str, Any]] = {}
        for vm in vms if vms is not None else repo.list_vms():
            key = (str(vm.get("map_version") or ""), str(vm.get("protocol") or ""))
            if not key[0] or key in documents:
                continue
            document = repo.map_by_version(key[0], key[1])
            if document:
                documents[key] = document
        return documents

    def _sources(vm_ids: set[str] | None = None, *, include_disk_keys: bool = True) -> list[dict[str, Any]]:
        vms = [vm for vm in repo.list_vms() if vm_ids is None or str(vm["id"]) in vm_ids]
        live = {str(vm["id"]): sample for vm in vms if (sample := bus.latest_tags(str(vm["id"]))) is not None}
        roots = _telemetry_roots() if include_disk_keys else ()
        return describe_sources(vms, _source_documents(vms), live, roots, include_disk_keys=include_disk_keys)

    def _selected_vm_ids(requested: list[str] | None) -> list[str]:
        known = {str(vm["id"]) for vm in repo.list_vms()}
        if not requested:
            return sorted(known)
        return [vm_id for vm_id in requested if vm_id in known]

    def _measurement_rows(vm_ids: list[str], date_from: datetime | None, date_to: datetime | None, *, today_if_open: bool = False, point_cap: int | None = None) -> tuple[list[Any], bool, bool]:
        start, end = date_from, date_to
        realtime = start is None and end is None
        if today_if_open and realtime:
            now = datetime.now().astimezone()
            start = now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        rows, truncated = query_measurements(
            _telemetry_roots(),
            _telemetry_stores(),
            vm_ids=set(vm_ids),
            date_from=start,
            date_to=end,
            point_cap=point_cap,
            recent=realtime,
        )
        return rows, truncated, realtime

    @app.get("/api/v1/telemetry/catalog")
    async def telemetry_catalog(request: Request, vm_id: list[str] | None = Query(default=None)):
        current_user(request, repo, cfg)
        selected = set(_selected_vm_ids(vm_id))
        return {"sources": await asyncio.to_thread(_sources, selected)}

    @app.get("/api/v1/telemetry/rows")
    async def telemetry_rows(
        request: Request,
        vm_id: list[str] | None = Query(default=None),
        tab: str = "analog",
        date_from: str | None = None,
        date_to: str | None = None,
        sort: str = "desc",
        page: int = Query(default=1, ge=1),
        column: list[str] | None = Query(default=None),
        scope: str = Query(default="history"),
    ):
        current_user(request, repo, cfg)
        active = tab if tab in {"analog", "discrete", "alarms", "gpio"} else "analog"
        selected = _selected_vm_ids(vm_id)
        start = parse_bound(date_from)
        end = parse_bound(date_to, end_of_day=True)
        names = {str(vm["id"]): str(vm["name"]) for vm in repo.list_vms()}
        if active in {"alarms", "gpio"}:
            listing = repo.list_active_alarms if scope == "open" else repo.list_alarm_events
            open_limit = 1_000 if scope == "open" else PAGE_SIZE
            events, total = await asyncio.to_thread(
                listing,
                selected,
                kind="gpio" if active == "gpio" else "alert",
                date_from=start.isoformat() if start else None,
                date_to=end.isoformat() if end else None,
                sort_desc=sort != "asc",
                offset=0 if scope == "open" else (page - 1) * PAGE_SIZE,
                limit=open_limit,
            )
            total_pages = 1 if scope == "open" else (max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE) if total else 1)
            page_eff = 1 if scope == "open" else min(page, total_pages)
            gpio_bcm = {}
            if active == "gpio":
                for vm in repo.list_vms():
                    vm_key = str(vm["id"])
                    if selected and vm_key not in selected:
                        continue
                    document = repo.map_by_version(str(vm.get("map_version") or ""), str(vm.get("protocol") or "")) or {}
                    gpio_bcm.update({(vm_key, str(field.get("name") or "")): field.get("bcm_pin") for field in document.get("fields", []) if isinstance(field, dict) and field.get("bcm_pin") is not None})
            rows = []
            for event in events:
                state = str(event["state"])
                if active == "gpio":
                    state_label = "Активно" if state == "active" else "Снято"
                else:
                    state_label = "Активна" if state == "active" else "Снята"
                created = datetime.fromisoformat(str(event["created_at"]))
                rows.append(
                    {
                        "time": format_timestamp(created),
                        "ts": created.isoformat(),
                        "vm_id": event["vm_id"],
                        "vm_name": names.get(str(event["vm_id"]), str(event["vm_id"])),
                        "name": event["name"],
                        "bcm_pin": gpio_bcm.get((str(event["vm_id"]), str(event["name"])), ""),
                        "state": state,
                        "state_label": state_label,
                        "class_label": "Авария" if event.get("triggers_incident") else "Алерт",
                    }
                )
            return {
                "tab": active,
                "columns": [],
                "rows": rows,
                "page": page_eff,
                "total_pages": total_pages,
                "total_rows": total,
                "page_size": open_limit if scope == "open" else PAGE_SIZE,
                "truncated": False,
            }
        sources = await asyncio.to_thread(_sources, set(selected))
        columns = column_defs(sources, active, column or None)
        measurements, total, page_used = await asyncio.to_thread(
            query_window,
            _telemetry_roots(),
            _telemetry_stores(),
            vm_ids=set(selected),
            date_from=start,
            date_to=end,
            page=page,
            page_size=PAGE_SIZE,
            sort_desc=sort != "asc",
        )
        payload = page_table(
            measurements,
            tab=active,
            columns=columns,
            vm_names=names,
            sort_desc=sort != "asc",
            page=page_used,
            total_override=total,
            already_paged=True,
        )
        payload["truncated"] = False
        return payload

    @app.get("/api/v1/telemetry/series")
    async def telemetry_series(
        request: Request,
        vm_id: list[str] | None = Query(default=None),
        table: str = "analog",
        date_from: str | None = None,
        date_to: str | None = None,
        column: list[str] | None = Query(default=None),
    ):
        current_user(request, repo, cfg)
        active = "discrete" if table == "discrete" else "analog"
        selected = _selected_vm_ids(vm_id)
        start = parse_bound(date_from)
        end = parse_bound(date_to, end_of_day=True)
        measurements, _truncated, realtime = await asyncio.to_thread(
            _measurement_rows, selected, start, end, today_if_open=True, point_cap=CHART_POINT_CAP
        )
        sources = await asyncio.to_thread(_sources, set(selected))
        labels = {item["key"]: item["label"] for item in column_defs(sources, active, None)}
        fields = column or list(labels)
        return chart_payload(
            measurements,
            table=active,
            vm_ids=selected,
            vm_names={str(vm["id"]): str(vm["name"]) for vm in repo.list_vms()},
            labels=labels,
            fields=fields,
            realtime=realtime,
        )

    @app.get("/api/v1/telemetry/export")
    async def telemetry_export(
        request: Request,
        vm_id: list[str] | None = Query(default=None),
        tab: str = "analog",
        date_from: str | None = None,
        date_to: str | None = None,
        sort: str = "desc",
        column: list[str] | None = Query(default=None),
    ):
        current_user(request, repo, cfg)
        active = tab if tab in {"analog", "discrete", "alarms", "gpio"} else "analog"
        selected = _selected_vm_ids(vm_id)
        names = {str(vm["id"]): str(vm["name"]) for vm in repo.list_vms()}
        if active in {"alarms", "gpio"}:
            events, _total = repo.list_alarm_events(
                selected,
                kind="gpio" if active == "gpio" else "alert",
                date_from=parse_bound(date_from).isoformat() if parse_bound(date_from) else None,
                date_to=parse_bound(date_to, end_of_day=True).isoformat() if parse_bound(date_to, end_of_day=True) else None,
                sort_desc=sort != "asc",
                offset=0,
                limit=10_000,
            )
            rows = []
            gpio_bcm = {}
            if active == "gpio":
                for vm in repo.list_vms():
                    vm_key = str(vm["id"])
                    if selected and vm_key not in selected:
                        continue
                    document = repo.map_by_version(str(vm.get("map_version") or ""), str(vm.get("protocol") or "")) or {}
                    gpio_bcm.update({(vm_key, str(field.get("name") or "")): field.get("bcm_pin") for field in document.get("fields", []) if isinstance(field, dict) and field.get("bcm_pin") is not None})
            for event in events:
                state = str(event["state"])
                created = datetime.fromisoformat(str(event["created_at"]))
                rows.append(
                    {
                        "time": format_timestamp(created),
                        "vm_name": names.get(str(event["vm_id"]), str(event["vm_id"])),
                        "name": event["name"],
                        "class_label": "Авария" if event.get("triggers_incident") else "Алерт",
                        "bcm_pin": gpio_bcm.get((str(event["vm_id"]), str(event["name"])), ""),
                        "state_label": ("Активно" if state == "active" else "Снято") if active == "gpio" else ("Активна" if state == "active" else "Снята"),
                    }
                )
            payload = {"tab": active, "rows": rows}
        else:
            measurements, total, _page_used = query_window(
                _telemetry_roots(),
                _telemetry_stores(),
                vm_ids=set(selected),
                date_from=parse_bound(date_from),
                date_to=parse_bound(date_to, end_of_day=True),
                page=1,
                page_size=READ_ROW_CAP,
                sort_desc=sort != "asc",
            )
            columns = column_defs(_sources(set(selected)), active, column or None)
            payload = page_table(
                measurements,
                tab=active,
                columns=columns,
                vm_names=names,
                sort_desc=sort != "asc",
                page=1,
                page_size=max(len(measurements), 1),
                total_override=total,
                already_paged=True,
            )
        text = "\ufeff" + rows_as_csv(payload)
        filename = {"alarms": "alarms.csv", "gpio": "gpio.csv"}.get(active, f"{active}.csv")
        return Response(content=text, media_type="text/csv; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="{filename}"'})

    def _export_path(suffix: str) -> Path:
        directory = cfg.data_root / ".exports"
        directory.mkdir(parents=True, exist_ok=True)
        handle = tempfile.NamedTemporaryFile(prefix="blackbox_", suffix=suffix, dir=directory, delete=False)
        handle.close()
        return Path(handle.name)

    async def _run_export_job(job_id: str, builder: Any, filename: str) -> None:
        repo.update_export_job(job_id, state="running", progress=10)
        try:
            path = await asyncio.to_thread(builder)
            current = repo.get_export_job(job_id)
            if current is None or current["state"] == "canceled":
                Path(path).unlink(missing_ok=True)
                return
            repo.update_export_job(
                job_id, state="completed", progress=100, result_path=str(path), filename=filename
            )
        except Exception as exc:
            logger.exception("Export job %s failed", job_id)
            repo.update_export_job(job_id, state="failed", progress=100, message=str(exc)[:1000])
        finally:
            export_tasks.pop(job_id, None)

    def _queue_export(kind: str, params: dict[str, Any], builder: Any, filename: str) -> dict[str, Any]:
        job = repo.create_export_job(kind, params)
        job_id = str(job["id"])
        export_tasks[job_id] = asyncio.create_task(_run_export_job(job_id, builder, filename))
        return job

    def _video_roots() -> list[Path]:
        roots = [cfg.data_root]
        for resource in repo.list_resources():
            if resource.get("kind") == "storage" and resource.get("approved") and resource.get("available") and resource.get("path"):
                roots.append(Path(str(resource["path"])))
        resolved: list[Path] = []
        for root in roots:
            try:
                path = root.resolve()
            except OSError:
                continue
            if path not in resolved:
                resolved.append(path)
        return resolved

    def _safe_video_path(raw: Any, roots: list[Path]) -> Path | None:
        if not raw:
            return None
        try:
            path = Path(str(raw)).resolve(strict=True)
            if not path.is_file() or not any(path == root or root in path.parents for root in roots):
                return None
            return path
        except OSError:
            return None

    def _csv_bytes(headers: list[str], rows: list[list[Any]]) -> bytes:
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer, delimiter=";")
        writer.writerow(headers)
        writer.writerows([[excel_csv_value(cell) for cell in row] for row in rows])
        return ("\ufeff" + buffer.getvalue()).encode("utf-8")

    def _incident_export(incident_id: str) -> Path:
        incident = repo.get_incident(incident_id)
        if incident is None:
            raise HTTPException(404, detail={"code": "not_found", "message": "Инцидент не найден"})
        vm_id = str(incident["vm_id"])
        start = parse_bound(str(incident.get("telemetry_from") or incident["started_at"]))
        end = parse_bound(str(incident.get("telemetry_to") or incident.get("last_alert_at")))
        measurements, truncated = query_measurements(
            _telemetry_roots(),
            _telemetry_stores(),
            vm_ids={vm_id},
            date_from=start,
            date_to=end,
        )
        measurements.sort(key=lambda row: (row.captured_at, row.seq))
        analog_fields = sorted({key for row in measurements for key in row.analog})
        discrete_fields = sorted({key for row in measurements for key in row.discrete})
        analog_rows = [[row.captured_at.isoformat(), row.vm_id, *[row.analog.get(key, "") for key in analog_fields]] for row in measurements]
        discrete_rows = [[row.captured_at.isoformat(), row.vm_id, *[int(bool(row.discrete.get(key))) if row.discrete.get(key) is not None else "" for key in discrete_fields]] for row in measurements]
        incident_video_names = sorted({
            Path(str(raw)).name
            for episode in incident.get("episodes", [])
            for raw in (episode.get("paths") or ([episode.get("path")] if episode.get("path") else []))
            if raw
        })
        alarm_rows = [[item["created_at"], item["kind"], item["name"], item["state"], ", ".join(incident_video_names)] for item in incident.get("alerts", [])]
        emergency_rows = repo.list_emergency_events([vm_id], date_from=start.isoformat(), date_to=end.isoformat())
        names = {str(vm["id"]): str(vm["name"]) for vm in repo.list_vms()}
        chart = chart_payload(
            measurements,
            table="analog",
            vm_ids=[vm_id],
            vm_names=names,
            labels={key: key for key in analog_fields},
            fields=analog_fields,
            realtime=False,
        )
        metadata = dict(incident)
        metadata["vm_name"] = names.get(vm_id, vm_id)
        metadata["telemetry_truncated"] = truncated
        path = _export_path(".zip")
        roots = _video_roots()
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=5) as archive:
            archive.writestr("incident.json", json.dumps(metadata, ensure_ascii=False, indent=2))
            archive.writestr("alarms.csv", _csv_bytes(["Время", "Тип", "Название", "Состояние", "Видео"], alarm_rows))
            archive.writestr("emergency.csv", _csv_bytes(["ВМ", "Начало", "Окончание", "Правило", "Условие", "Инцидент"], [[vm_id, row["started_at"], row["ended_at"], row["rule_name"], row["expression"], row.get("incident_id") or ""] for row in emergency_rows]))
            archive.writestr("telemetry/analog.csv", _csv_bytes(["Время UTC", "ВМ", *analog_fields], analog_rows))
            archive.writestr("telemetry/discrete.csv", _csv_bytes(["Время UTC", "ВМ", *discrete_fields], discrete_rows))
            archive.writestr("charts/analog.json", json.dumps(chart, ensure_ascii=False))
            video_manifest: list[dict[str, Any]] = []
            by_camera: dict[str, list[Any]] = {}
            for episode in incident.get("episodes", []):
                by_camera.setdefault(str(episode["camera_id"]), []).extend(
                    episode.get("paths") or ([episode.get("path")] if episode.get("path") else [])
                )
            with tempfile.TemporaryDirectory(prefix="blackbox_incident_") as temp:
                for camera_id, paths in by_camera.items():
                    stored: list[Path] = []
                    for raw in paths:
                        approved = approved_file(raw, roots)
                        if approved is not None and approved not in stored:
                            stored.append(approved)
                    if len(stored) == 1 and stored[0].name == f"{camera_id}.mp4":
                        archive.write(stored[0], f"videos/{camera_id}.mp4", compress_type=zipfile.ZIP_STORED)
                        video_manifest.append({
                            "state": "included",
                            "path": str(stored[0]),
                            "mode": "stored",
                            "segments": [str(stored[0])],
                            "omitted": [],
                            "gaps": [],
                            "camera_id": camera_id,
                        })
                        continue
                    merged = Path(temp) / f"{camera_id}.mp4"
                    try:
                        result = merge_camera_segments(paths, merged, roots=roots, range_start=start, range_end=end)
                    except ExportError as exc:
                        result = {"state": "error", "message": str(exc), "segments": [str(value) for value in paths]}
                    if result.get("state") == "included":
                        archive.write(merged, f"videos/{camera_id}.mp4", compress_type=zipfile.ZIP_STORED)
                    result["camera_id"] = camera_id
                    video_manifest.append(result)
            archive.writestr("videos/manifest.json", json.dumps(video_manifest, ensure_ascii=False, indent=2))
        return path

    @app.get("/api/v1/video/incidents/{incident_id}/export")
    async def video_incident_export(incident_id: str, request: Request, background: bool = False):
        current_user(request, repo, cfg)
        if background:
            if repo.get_incident(incident_id) is None:
                raise HTTPException(404, detail={"code": "not_found", "message": "Инцидент не найден"})
            job = _queue_export(
                "incident", {"incident_id": incident_id}, lambda: _incident_export(incident_id), f"incident_{incident_id}.zip"
            )
            return JSONResponse(job, status_code=202)
        path = await asyncio.to_thread(_incident_export, incident_id)
        return FileResponse(
            path,
            media_type="application/zip",
            filename=f"incident_{incident_id}.zip",
            background=BackgroundTask(lambda: path.unlink(missing_ok=True)),
        )

    @app.get("/api/v1/telemetry/export-package")
    async def telemetry_export_package(
        request: Request,
        vm_id: list[str] | None = Query(default=None),
        date_from: str | None = None,
        date_to: str | None = None,
        sort: str = "desc",
        format: Literal["zip", "xlsx"] = "zip",
        background: bool = False,
        include: list[str] | None = Query(default=None),
        analog_column: list[str] | None = Query(default=None),
        discrete_column: list[str] | None = Query(default=None),
    ):
        current_user(request, repo, cfg)
        selected = _selected_vm_ids(vm_id)
        start = parse_bound(date_from)
        end = parse_bound(date_to, end_of_day=True)
        if start is None or end is None:
            raise HTTPException(422, detail={"code": "date_range_required", "message": "Для экспорта укажите начало и конец периода"})
        if start > end:
            start, end = end, start
        allowed = {"analog", "discrete", "alarms", "gpio", "emergency", "incidents", "video"}
        chosen = set(include or allowed)
        if not chosen or not chosen <= allowed:
            raise HTTPException(422, detail={"code": "invalid_export_tables", "message": "Выберите допустимые разделы экспорта"})
        available = _sources(set(selected))
        valid_columns = {
            "analog": {str(field.get("key")) for source in available for field in source.get("analog", []) if field.get("key")},
            "discrete": {str(field.get("key")) for source in available for field in source.get("discrete", []) if field.get("key")},
        }
        requested_columns = {
            "analog": set(analog_column or []),
            "discrete": set(discrete_column or []),
        }
        for key in requested_columns:
            requested_columns[key] &= valid_columns[key]
            if key in chosen and (analog_column if key == "analog" else discrete_column) and not requested_columns[key]:
                raise HTTPException(422, detail={"code": "invalid_export_columns", "message": "В выбранных разделах нет допустимых полей"})

        def build_package() -> Path:
            names = {str(vm["id"]): str(vm["name"]) for vm in repo.list_vms()}
            measurements, truncated = query_measurements(
                _telemetry_roots(), _telemetry_stores(), vm_ids=set(selected), date_from=start, date_to=end
            )
            measurements.sort(key=lambda row: (row.captured_at, row.seq), reverse=sort != "asc")
            analog_fields = sorted({key for row in measurements for key in row.analog})
            discrete_fields = sorted({key for row in measurements for key in row.discrete})
            if "analog" in chosen and requested_columns["analog"]:
                analog_fields = [key for key in analog_fields if key in requested_columns["analog"]]
            if "discrete" in chosen and requested_columns["discrete"]:
                discrete_fields = [key for key in discrete_fields if key in requested_columns["discrete"]]
            alarms, _ = repo.list_alarm_events(selected, kind="alert", date_from=start.isoformat(), date_to=end.isoformat(), sort_desc=sort != "asc", limit=1_000_000)
            gpio, _ = repo.list_alarm_events(selected, kind="gpio", date_from=start.isoformat(), date_to=end.isoformat(), sort_desc=sort != "asc", limit=1_000_000)
            emergency = repo.list_emergency_events(selected, date_from=start.isoformat(), date_to=end.isoformat(), sort_desc=sort != "asc")
            incidents = repo.list_incidents_overlapping(
                vm_ids=selected, date_from=start.isoformat(), date_to=end.isoformat()
            )
            gpio_bcm: dict[tuple[str, str], int] = {}
            for vm in repo.list_vms():
                vm_key = str(vm["id"])
                if selected and vm_key not in selected:
                    continue
                document = repo.map_by_version(str(vm.get("map_version") or ""), str(vm.get("protocol") or "")) or {}
                for field in document.get("fields", []):
                    if isinstance(field, dict) and field.get("bcm_pin") is not None:
                        gpio_bcm[(vm_key, str(field.get("name") or ""))] = int(field["bcm_pin"])
            incident_video_by_alarm: dict[tuple[str, str, str, str], list[str]] = {}
            for incident in incidents:
                paths = [
                    Path(str(raw)).name
                    for episode in incident.get("episodes", [])
                    for raw in (episode.get("paths") or ([episode.get("path")] if episode.get("path") else []))
                    if raw
                ]
                for alarm in incident.get("alerts", []):
                    key = (str(alarm["vm_id"]), str(alarm["name"]), str(alarm["state"]), str(alarm["created_at"]))
                    incident_video_by_alarm[key] = sorted(set(paths))
            table_rows: dict[str, tuple[list[str], list[list[Any]]]] = {
                "analog": (["Время UTC", "ВМ", *analog_fields], [[r.captured_at.isoformat(), names.get(r.vm_id, r.vm_id), *[r.analog.get(key, "") for key in analog_fields]] for r in measurements]),
                "discrete": (["Время UTC", "ВМ", *discrete_fields], [[r.captured_at.isoformat(), names.get(r.vm_id, r.vm_id), *[int(bool(r.discrete.get(key))) if r.discrete.get(key) is not None else "" for key in discrete_fields]] for r in measurements]),
                "alarms": (["Время UTC", "ВМ", "Тип", "Название", "Состояние", "Видео"], [[row["created_at"], names.get(str(row["vm_id"]), row["vm_id"]), "Авария" if row.get("triggers_incident") else "Алерт", row["name"], row["state"], ", ".join(incident_video_by_alarm.get((str(row["vm_id"]), str(row["name"]), str(row["state"]), str(row["created_at"])), []))] for row in alarms]),
                "gpio": (["Время UTC", "ВМ", "BCM", "Название", "Состояние"], [[row["created_at"], names.get(str(row["vm_id"]), row["vm_id"]), gpio_bcm.get((str(row["vm_id"]), str(row["name"])), ""), row["name"], row["state"]] for row in gpio]),
                "emergency": (["ВМ", "Дата начала", "Время начала", "Дата окончания", "Время окончания", "Правило", "Условие", "Инцидент"], [[names.get(str(row["vm_id"]), row["vm_id"]), str(row.get("started_at") or "")[:10], str(row.get("started_at") or "")[11:19], str(row.get("ended_at") or "")[:10], str(row.get("ended_at") or "")[11:19], row["rule_name"], row["expression"], row.get("incident_id") or ""] for row in emergency]),
                "incidents": (["ID", "ВМ", "Состояние", "Начало", "Последний алерт", "Окончание окна", "Алерты", "Видео"], [[row["id"], names.get(str(row["vm_id"]), row["vm_id"]), row["state"], row["started_at"], row["last_alert_at"], row.get("telemetry_to") or "", ", ".join(item["name"] for item in row.get("alerts", [])), ", ".join(path for episode in row.get("episodes", []) for path in (episode.get("paths") or ([episode.get("path")] if episode.get("path") else [])))] for row in incidents]),
            }
            path = _export_path(".zip" if format == "zip" else ".xlsx")
            if format == "xlsx":
                from openpyxl import Workbook
                workbook = Workbook(write_only=True)
                for key in ("analog", "discrete", "alarms", "gpio", "emergency", "incidents"):
                    if key not in chosen:
                        continue
                    headers, rows = table_rows[key]
                    sheet = workbook.create_sheet(key[:31])
                    sheet.append(headers)
                    for row in rows:
                        sheet.append(row)
                manifest = workbook.create_sheet("Экспорт")
                manifest.append(["Поле", "Значение"])
                manifest.append(["Начало UTC", start.isoformat()])
                manifest.append(["Конец UTC", end.isoformat()])
                manifest.append(["Обрезана телеметрия", str(truncated)])
                manifest.append(["Видео", "В Excel файлы видео не встраиваются; скачайте ZIP экспорт инцидента"])
                workbook.save(path)
                return path

            roots = _video_roots()
            with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=5) as archive:
                for key, (headers, rows) in table_rows.items():
                    if key in chosen:
                        archive.writestr(f"{key}.csv", _csv_bytes(headers, rows))
                manifest = {"from": start.isoformat(), "to": end.isoformat(), "vm_ids": selected, "included": sorted(chosen), "telemetry_truncated": truncated}
                archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
                if "video" in chosen:
                    media_manifest: list[dict[str, Any]] = []
                    by_camera: dict[str, list[Any]] = {}
                    for incident in incidents:
                        for episode in incident.get("episodes", []):
                            by_camera.setdefault(str(episode["camera_id"]), []).extend(
                                episode.get("paths") or ([episode.get("path")] if episode.get("path") else [])
                            )
                    # Include all incident and motion segments overlapping the range, not only
                    # the limited incident listing above.
                    for segment in repo.list_video_segments(
                        date_from=start.isoformat(), date_to=end.isoformat(), vm_ids=selected
                    ):
                        by_camera.setdefault(str(segment["camera_id"]), []).append(segment["path"])
                    with tempfile.TemporaryDirectory(prefix="blackbox_range_") as temp:
                        for camera_id, paths in by_camera.items():
                            merged = Path(temp) / f"{camera_id}.mp4"
                            try:
                                result = merge_camera_segments(paths, merged, roots=roots, range_start=start, range_end=end)
                            except ExportError as exc:
                                result = {"state": "error", "message": str(exc), "segments": [str(value) for value in paths]}
                            if result.get("state") == "included":
                                archive.write(merged, f"videos/{camera_id}.mp4", compress_type=zipfile.ZIP_STORED)
                            result["camera_id"] = camera_id
                            media_manifest.append(result)
                    archive.writestr("videos/manifest.json", json.dumps(media_manifest, ensure_ascii=False, indent=2))
            return path

        suffix = ".zip" if format == "zip" else ".xlsx"
        if background:
            job = _queue_export(
                "range",
                {
                    "vm_ids": selected,
                    "date_from": start.isoformat(),
                    "date_to": end.isoformat(),
                    "format": format,
                    "include": sorted(chosen),
                },
                build_package,
                f"blackbox_export{suffix}",
            )
            return JSONResponse(job, status_code=202)
        path = await asyncio.to_thread(build_package)
        media_type = "application/zip" if format == "zip" else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        return FileResponse(path, media_type=media_type, filename=f"blackbox_export{suffix}", background=BackgroundTask(lambda: path.unlink(missing_ok=True)))

    @app.post("/api/v1/export-jobs")
    async def create_export_job(payload: ExportJobRequest, request: Request):
        current_user(request, repo, cfg)
        if payload.kind == "incident":
            if not payload.incident_id:
                raise HTTPException(422, detail={"code": "incident_required", "message": "Укажите инцидент"})
            return await video_incident_export(payload.incident_id, request, background=True)
        return await telemetry_export_package(
            request,
            vm_id=payload.vm_ids or None,
            date_from=payload.date_from,
            date_to=payload.date_to,
            sort=payload.sort,
            format=payload.format,
            background=True,
            include=payload.include or None,
            analog_column=payload.analog_columns or None,
            discrete_column=payload.discrete_columns or None,
        )

    @app.get("/api/v1/export-jobs/{job_id}")
    async def export_job_status(job_id: str, request: Request):
        current_user(request, repo, cfg)
        job = repo.get_export_job(job_id)
        if job is None:
            raise HTTPException(404, detail={"code": "not_found", "message": "Задание экспорта не найдено"})
        return job

    @app.delete("/api/v1/export-jobs/{job_id}")
    async def cancel_export_job(job_id: str, request: Request):
        current_user(request, repo, cfg)
        job = repo.get_export_job(job_id)
        if job is None:
            raise HTTPException(404, detail={"code": "not_found", "message": "Задание экспорта не найдено"})
        if job["state"] in {"queued", "running"}:
            repo.update_export_job(job_id, state="canceled", message="Отменено пользователем")
        return repo.get_export_job(job_id)

    @app.get("/api/v1/export-jobs/{job_id}/download")
    async def download_export_job(job_id: str, request: Request):
        current_user(request, repo, cfg)
        job = repo.get_export_job(job_id)
        if job is None:
            raise HTTPException(404, detail={"code": "not_found", "message": "Задание экспорта не найдено"})
        if job["state"] != "completed" or not job.get("result_path"):
            raise HTTPException(409, detail={"code": "export_not_ready", "message": "Экспорт ещё не готов"})
        path = Path(str(job["result_path"]))
        if not path.is_file():
            raise HTTPException(410, detail={"code": "export_expired", "message": "Файл экспорта удалён"})
        suffix = path.suffix.lower()
        media_type = "application/zip" if suffix == ".zip" else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        return FileResponse(path, media_type=media_type, filename=str(job.get("filename") or path.name))

    @app.get("/dashboard", response_class=HTMLResponse)
    async def dashboard(request: Request):
        try:
            account = current_user(request, repo, cfg)
        except HTTPException:
            return _login_redirect(request)
        sources = await asyncio.to_thread(_sources, include_disk_keys=False)
        return templates.TemplateResponse(
            request=request,
            name="dashboard.html",
            context={"user": account, "sources": [item for item in sources if item.get("protocol") != "gpio"]},
        )

    @app.get("/data", response_class=HTMLResponse)
    async def data_page(request: Request):
        try:
            account = current_user(request, repo, cfg)
        except HTTPException:
            return _login_redirect(request)
        return templates.TemplateResponse(request=request, name="data.html", context={"user": account, "vms": repo.list_vms()})

    @app.get("/incidents", response_class=HTMLResponse)
    async def incidents_page(request: Request):
        try:
            account = current_user(request, repo, cfg)
        except HTTPException:
            return _login_redirect(request)
        return templates.TemplateResponse(request=request, name="incidents.html", context={"user": account, "vms": repo.list_vms()})

    @app.get("/recordings", response_class=HTMLResponse)
    async def recordings_page(request: Request):
        try:
            account = current_user(request, repo, cfg)
        except HTTPException:
            return _login_redirect(request)
        return templates.TemplateResponse(request=request, name="recordings.html", context={"user": account})

    @app.get("/alarms", response_class=HTMLResponse)
    async def alarms_page(request: Request):
        try:
            account = current_user(request, repo, cfg)
        except HTTPException:
            return RedirectResponse("/login", status_code=303)
        return templates.TemplateResponse(request=request, name="alarms.html", context={"user": account})

    @app.get("/incidents/{incident_id}", response_class=HTMLResponse)
    async def incident_detail_page(incident_id: str, request: Request):
        try:
            account = current_user(request, repo, cfg)
        except HTTPException:
            return _login_redirect(request)
        incident = repo.get_incident(incident_id)
        if incident is None:
            return RedirectResponse("/incidents", status_code=303)
        vm = repo.get_vm(str(incident["vm_id"]))
        incident["vm_name"] = str(vm["name"]) if vm else str(incident["vm_id"])
        return templates.TemplateResponse(
            request=request,
            name="incident_detail.html",
            context={"user": account, "incident": incident, "vm_name": incident["vm_name"]},
        )

    @app.get("/charts", response_class=HTMLResponse)
    async def charts_page(request: Request):
        try:
            account = current_user(request, repo, cfg)
        except HTTPException:
            return _login_redirect(request)
        return templates.TemplateResponse(request=request, name="charts.html", context={"user": account, "vms": repo.list_vms()})

    @app.get("/vms", response_class=HTMLResponse)
    async def vms_page(request: Request):
        try:
            account = current_user(request, repo, cfg)
        except HTTPException:
            return _login_redirect(request)
        return templates.TemplateResponse(request=request, name="vms.html", context=_vms_page_context(account))

    @app.get("/vms/{vm_id}", response_class=HTMLResponse)
    async def vm_page(vm_id: str, request: Request):
        try:
            account = current_user(request, repo, cfg)
        except HTTPException:
            return _login_redirect(request)
        vm = repo.get_vm(vm_id)
        if vm is None:
            return RedirectResponse("/vms", status_code=303)
        return templates.TemplateResponse(request=request, name="vms.html", context=_vms_page_context(account, selected_vm_id=vm_id))

    @app.get("/admin/vms", response_class=HTMLResponse)
    async def admin_vms_page(request: Request):
        account = _require_admin_html(request)
        if isinstance(account, RedirectResponse):
            return account
        return RedirectResponse("/vms", status_code=303)

    @app.get("/admin/vms/{vm_id}/edit", response_class=HTMLResponse)
    async def edit_vm_page(vm_id: str, request: Request):
        account = _require_admin_html(request)
        if isinstance(account, RedirectResponse):
            return account
        vm = repo.get_vm(vm_id)
        if vm is None:
            return RedirectResponse("/vms", status_code=303)
        groups = _approved_resource_groups(repo)
        read_ids = [
            str(item.get("resource_id"))
            for item in (vm.get("read_resources") or vm.get("resources") or [])
            if isinstance(item, dict) and item.get("resource_id")
        ]
        document = repo.map_by_version(vm["map_version"], vm["protocol"]) or {}
        gpio_pins = [
            {
                "bcm_pin": pin.bcm_pin,
                "name": pin.name,
                "trigger_level": pin.trigger_level,
                "hold_sec": pin.hold_sec,
                "pull": pin.pull,
                "invert": pin.invert,
            }
            for pin in pins_from_fields(document.get("fields") or [])
        ]
        return templates.TemplateResponse(
            request=request,
            name="vm_edit.html",
            context={
                "user": account,
                "vm": vm,
                "maps": repo.list_maps(),
                "active_protocol": vm["protocol"],
                "reader": (vm.get("config") or {}).get("reader") or {},
                "storage": (vm.get("config") or {}).get("storage") or {},
                "buffer": (vm.get("config") or {}).get("buffer") or {},
                "selected_read_ids": read_ids,
                "current_storage_id": vm.get("storage_resource_id") or "",
                "gpio_pins": gpio_pins,
                **groups,
            },
        )

    @app.get("/admin/users", response_class=HTMLResponse)
    async def admin_users_page(request: Request):
        account = _require_admin_html(request)
        if isinstance(account, RedirectResponse):
            return account
        return templates.TemplateResponse(request=request, name="users.html", context={"user": account})

    @app.get("/admin/network", response_class=HTMLResponse)
    async def admin_network_page(request: Request):
        account = _require_admin_html(request)
        if isinstance(account, RedirectResponse):
            return account
        try:
            settings = await asyncio.to_thread(network_status)
            error = None
        except NetworkConfigError as exc:
            settings = None
            error = str(exc)
        return templates.TemplateResponse(request=request, name="network.html", context={"user": account, "settings": settings, "network_error": error})

    @app.get("/admin/maps", response_class=HTMLResponse)
    async def admin_maps_page(request: Request):
        account = _require_admin_html(request)
        if isinstance(account, RedirectResponse):
            return account
        return templates.TemplateResponse(
            request=request,
            name="maps.html",
            context={"user": account, "maps": repo.list_maps()},
        )

    @app.get("/admin/resources", response_class=HTMLResponse)
    async def resources_page(request: Request):
        account = _require_admin_html(request)
        if isinstance(account, RedirectResponse):
            return account
        resources = repo.list_resources()
        read_groups = []
        for kind in inventory_kinds():
            devices = [item for item in resources if item.get("kind") == kind]
            if not devices:
                continue
            meta = _page_meta(len(devices), 1, LIST_PAGE_SIZE)
            read_groups.append(
                {
                    "kind": kind,
                    "label": KIND_LABELS.get(kind, kind),
                    "devices": devices[: meta["page_size"]],
                    "page": 1,
                    "total_pages": meta["total_pages"],
                    "total_rows": meta["total_rows"],
                    "page_size": meta["page_size"],
                }
            )
        storage_all = [r for r in resources if r.get("kind") == ResourceKind.STORAGE.value]
        storage_meta = _page_meta(len(storage_all), 1, LIST_PAGE_SIZE)
        return templates.TemplateResponse(
            request=request,
            name="resources.html",
            context={
                "user": account,
                "resources": resources,
                "read_resource_groups": read_groups,
                "read_resources": [r for r in resources if r.get("kind") != ResourceKind.STORAGE.value],
                "storage_resources": storage_all[: storage_meta["page_size"]],
                "storage_page": 1,
                "storage_total_pages": storage_meta["total_pages"],
                "storage_total_rows": storage_meta["total_rows"],
                "storage_page_size": storage_meta["page_size"],
            },
        )

    @app.get("/cameras", response_class=HTMLResponse)
    async def cameras_page(request: Request):
        account = _require_admin_html(request)
        if isinstance(account, RedirectResponse):
            return account
        return templates.TemplateResponse(request=request, name="cameras.html", context={"user": account})

    @app.get("/admin/logs", response_class=HTMLResponse)
    async def admin_logs_page(request: Request):
        account = _require_admin_html(request)
        if isinstance(account, RedirectResponse):
            return account
        return RedirectResponse("/vms", status_code=303)

    return app


app = create_app()
