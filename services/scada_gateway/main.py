"""Poll Hub for raw machine images and serve them as Modbus TCP.

SCADA points at this process the way it used to point at a controller:
same function code, same PDU address, same unit id unless the VM overrides it.
Register values are not scaled.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import urllib.request
from urllib.error import HTTPError, URLError

from services.scada_gateway.bank import RegisterBank
from services.scada_gateway.protocol import handle_client


logger = logging.getLogger("blackbox.scada")


def fetch_image(hub_url: str, token: str) -> dict:
    request = urllib.request.Request(
        f"{hub_url.rstrip('/')}/api/v1/internal/scada/image",
        headers={"X-Scada-Token": token},
        method="GET",
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        body = response.read().decode("utf-8")
    return json.loads(body) if body else {}


def _unit_signature(payload: dict) -> tuple:
    devices = tuple(
        sorted(
            (int(item.get("unit_id", 0)), str(item.get("vm_id") or ""), str(item.get("quality") or ""))
            for item in (payload.get("devices") or [])
            if isinstance(item, dict)
        )
    )
    conflicts = tuple(
        sorted(
            (
                int(item.get("unit_id", 0)),
                str(item.get("served_vm_id") or ""),
                tuple(str(vm_id) for vm_id in (item.get("vm_ids") or [])),
            )
            for item in (payload.get("conflicts") or [])
            if isinstance(item, dict)
        )
    )
    return devices, conflicts


def _log_image(payload: dict) -> None:
    parts = []
    for item in payload.get("devices") or []:
        if isinstance(item, dict):
            parts.append(f"{item.get('unit_id')}={item.get('name')} ({item.get('quality')})")
    if parts:
        logger.info("SCADA units: %s", ", ".join(parts))
    else:
        logger.info("SCADA units: none")
    for item in payload.get("conflicts") or []:
        if not isinstance(item, dict):
            continue
        if item.get("served_vm_id"):
            logger.warning(
                "Modbus unit %s is served by %s; other VMs %s keep their native id and are hidden",
                item.get("unit_id"),
                item.get("served_vm_id"),
                ",".join(str(vm_id) for vm_id in (item.get("vm_ids") or [])),
            )
        else:
            logger.warning(
                "Modbus unit %s is claimed by %s; none of them is served until scada_unit_id values differ",
                item.get("unit_id"),
                ",".join(str(vm_id) for vm_id in (item.get("vm_ids") or [])),
            )


async def poll_loop(bank: RegisterBank, hub_url: str, token: str, interval: float) -> None:
    previous: tuple | None = None
    warned = False
    while True:
        try:
            payload = await asyncio.to_thread(fetch_image, hub_url, token)
            bank.replace(payload if isinstance(payload, dict) else {})
            signature = _unit_signature(payload if isinstance(payload, dict) else {})
            if signature != previous:
                _log_image(payload if isinstance(payload, dict) else {})
                previous = signature
            warned = False
        except (HTTPError, URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError) as exc:
            if not warned:
                logger.warning("SCADA image poll failed: %s", exc)
                warned = True
        await asyncio.sleep(interval)


async def serve(bank: RegisterBank, host: str, port: int, *, idle_sec: float = 120.0) -> None:
    async def _client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await handle_client(reader, writer, bank, idle_sec=idle_sec)

    server = await asyncio.start_server(_client, host, port)
    sockets = ", ".join(str(sock.getsockname()) for sock in (server.sockets or []))
    logger.info("Modbus TCP proxy listening on %s", sockets)
    async with server:
        await server.serve_forever()


async def run_async() -> None:
    logging.basicConfig(level=os.getenv("BB_LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s")
    hub_url = os.getenv("BB_HUB_URL", "http://hub:8080")
    token = os.getenv("BB_SCADA_TOKEN", "")
    host = os.getenv("BB_SCADA_LISTEN", "0.0.0.0")
    port = int(os.getenv("BB_SCADA_LISTEN_PORT", os.getenv("BB_SCADA_PORT", "502")))
    interval = max(0.05, float(os.getenv("BB_SCADA_POLL_SEC", "0.25")))
    stale_sec = float(os.getenv("BB_SCADA_STALE_SEC", "10"))
    idle_sec = max(1.0, float(os.getenv("BB_SCADA_IDLE_SEC", "120")))
    bank = RegisterBank(stale_sec=stale_sec)
    await asyncio.gather(
        serve(bank, host, port, idle_sec=idle_sec),
        poll_loop(bank, hub_url, token, interval),
    )


def run() -> int:
    try:
        asyncio.run(run_async())
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
