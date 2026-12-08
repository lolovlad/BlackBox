"""SCADA proxy serves the machine's raw Modbus words, not parsed tags."""

from __future__ import annotations

import asyncio
import socket
import struct
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from bb_platform.contracts import Quality, RawBatch, RawSample, VmProtocol
from services.hub.scada_image import ScadaImageStore
from services.scada_gateway.bank import RegisterBank
from services.scada_gateway.protocol import handle_client
from tests.test_hub_vnext import _client, _publish_map
from workers.modbus_tcp.main import ModbusTcpReader


def _batch(vm_id, sources, *, quality: Quality = Quality.GOOD, protocol: VmProtocol = VmProtocol.MODBUS_RTU) -> RawBatch:
    return RawBatch(
        vm_id=vm_id,
        protocol=protocol,
        map_version="map-v1",
        seq_start=1,
        samples=[RawSample(seq=1, captured_at=datetime.now(timezone.utc), sources=sources, quality=quality)],
    )


def _observe(store: ScadaImageStore, *, slave_id: int = 1, scada_unit_id: int | None = None, address_offset: int = 1, sources: dict | None = None, quality: Quality = Quality.GOOD, requests: list | None = None, protocol: str = "modbus_rtu"):
    vm_id = uuid4()
    reader = {"slave_id": slave_id, "unit_id": slave_id, "address_offset": address_offset}
    if scada_unit_id is not None:
        reader["scada_unit_id"] = scada_unit_id
    vm = {"id": str(vm_id), "name": f"machine-{slave_id}", "protocol": protocol}
    document = {
        "requests": requests
        or [
            {"name": "holding", "fc": 3, "address": 1, "count": 2},
            {"name": "coils", "fc": 1, "address": 16, "count": 2},
        ],
        "fields": [{"name": "Fgen", "type": "uint16", "source": "holding", "address": 1, "scale": 0.01}],
    }
    store.observe(
        vm,
        document,
        _batch(vm_id, sources if sources is not None else {"holding": [5000, 7], "coils": [True, False]}, quality=quality, protocol=VmProtocol(protocol)),
        {"reader": reader},
    )
    return str(vm_id)


def test_raw_words_stay_on_the_pdu_address_without_scaling():
    store = ScadaImageStore()
    vm_id = _observe(store, address_offset=0, requests=[{"name": "holding", "fc": 3, "address": 10, "count": 1}], sources={"holding": [5000]})
    image = store.snapshot({vm_id})
    assert image["conflicts"] == []
    device = image["devices"][0]
    assert device["unit_id"] == 1
    assert device["blocks"] == [{"fc": 3, "address": 9, "values": [5000]}]
    assert "Fgen" not in device
    assert device["blocks"][0]["values"][0] != 50


def test_duplicate_unit_is_not_served_until_one_id_is_explicit():
    store = ScadaImageStore()
    first = _observe(store, slave_id=1)
    second = _observe(store, slave_id=1)
    hidden = store.snapshot({first, second})
    assert hidden["devices"] == []
    assert hidden["conflicts"][0]["reason"] == "duplicate_unit"
    assert hidden["conflicts"][0]["served_vm_id"] is None

    third = _observe(store, slave_id=1, scada_unit_id=1)
    served = store.snapshot({first, second, third})
    assert [item["vm_id"] for item in served["devices"]] == [third]
    assert served["conflicts"][0]["served_vm_id"] == third


def test_failed_block_is_a_gap_and_bad_quality_clears_words():
    store = ScadaImageStore()
    vm_id = _observe(store, sources={"holding": [5000, 7], "coils": []}, quality=Quality.DEGRADED)
    device = store.snapshot({vm_id})["devices"][0]
    assert device["blocks"] == [{"fc": 3, "address": 1, "values": [5000, 7]}]
    assert device["gaps"] == [{"fc": 1, "address": 16, "count": 2}]

    _observe_same = ScadaImageStore()
    bad = _observe(_observe_same, sources={"holding": [], "coils": []}, quality=Quality.BAD)
    bad_device = _observe_same.snapshot({bad})["devices"][0]
    assert bad_device["quality"] == "bad"
    assert bad_device["blocks"] == []
    assert bad_device["gaps"]


class _Proxy:
    def __init__(self, bank: RegisterBank) -> None:
        self.bank = bank
        self.loop = asyncio.new_event_loop()
        self.ready = threading.Event()
        self.port = 0
        self._server: asyncio.Server | None = None
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self._serve())
        finally:
            self.loop.close()

    async def _serve(self) -> None:
        self._server = await asyncio.start_server(self._client, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        self.ready.set()
        try:
            async with self._server:
                await self._server.serve_forever()
        except asyncio.CancelledError:
            return

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await handle_client(reader, writer, self.bank, idle_sec=5)

    def start(self) -> int:
        self.thread.start()
        assert self.ready.wait(3)
        return self.port

    def stop(self) -> None:
        def _stop() -> None:
            if self._server is not None:
                self._server.close()

        self.loop.call_soon_threadsafe(_stop)
        self.thread.join(timeout=2)


def _exchange(port: int, unit: int, pdu: bytes) -> bytes:
    packet = struct.pack(">HHHB", 7, 0, len(pdu) + 1, unit) + pdu
    with socket.create_connection(("127.0.0.1", port), timeout=2) as sock:
        sock.settimeout(2)
        sock.sendall(packet)
        header = _recv(sock, 7)
        _tid, protocol, length, response_unit = struct.unpack(">HHHB", header)
        assert protocol == 0 and response_unit == unit
        return _recv(sock, length - 1)


def _recv(sock: socket.socket, count: int) -> bytes:
    chunks: list[bytes] = []
    remaining = count
    while remaining:
        chunk = sock.recv(remaining)
        assert chunk
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def test_modbus_tcp_proxy_returns_raw_pdu_and_rejects_writes():
    store = ScadaImageStore()
    vm_id = _observe(store)
    bank = RegisterBank(stale_sec=30)
    bank.replace(store.snapshot({vm_id}))
    proxy = _Proxy(bank)
    port = proxy.start()
    try:
        holding = ModbusTcpReader("127.0.0.1", port, unit_id=1, timeout=2, retries=1)
        assert holding.read([{"name": "holding", "fc": 3, "address": 1, "count": 2}]) == {"holding": [5000, 7]}
        assert holding.read([{"name": "one", "fc": 3, "address": 2, "count": 1}]) == {"one": [7]}
        coils = ModbusTcpReader("127.0.0.1", port, unit_id=1, timeout=2, retries=1)
        assert coils.read([{"name": "coils", "fc": 1, "address": 16, "count": 2}]) == {"coils": [True, False]}
        inputs = ModbusTcpReader("127.0.0.1", port, unit_id=1, timeout=2, retries=1)
        with pytest.raises(RuntimeError) as input_error:
            inputs.read([{"name": "input", "fc": 4, "address": 1, "count": 1}])
        assert "exception response: 2" in str(input_error.value.__cause__)
        missing = ModbusTcpReader("127.0.0.1", port, unit_id=9, timeout=2, retries=1)
        with pytest.raises(RuntimeError) as missing_error:
            missing.read([{"name": "holding", "fc": 3, "address": 1, "count": 1}])
        assert "exception response: 10" in str(missing_error.value.__cause__)
        write = _exchange(port, 1, struct.pack(">BHH", 6, 1, 99))
        assert write == bytes((0x86, 1))
    finally:
        proxy.stop()


def test_stale_or_failed_machine_is_gateway_exception():
    bank = RegisterBank(stale_sec=5)
    old = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat()
    bank.replace(
        {
            "devices": [
                {
                    "vm_id": "old",
                    "name": "old",
                    "unit_id": 4,
                    "quality": "good",
                    "captured_at": old,
                    "blocks": [{"fc": 3, "address": 0, "values": [1]}],
                    "gaps": [],
                }
            ]
        }
    )
    assert bank.read(4, 3, 0, 1) == 11
    bank.replace(
        {
            "devices": [
                {
                    "vm_id": "down",
                    "name": "down",
                    "unit_id": 4,
                    "quality": "bad",
                    "captured_at": datetime.now(timezone.utc).isoformat(),
                    "blocks": [],
                    "gaps": [{"fc": 3, "address": 0, "count": 1}],
                }
            ]
        }
    )
    assert bank.read(4, 3, 0, 1) == 11


def test_hub_image_exposes_raw_machine_words(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("BB_SCADA_TOKEN", "scada-test")
    monkeypatch.setenv("BB_DISCOVERY_SERIAL_PATHS", "/dev/ttyUSB0")
    with _client(tmp_path) as client:
        assert client.get("/api/v1/internal/scada/image").status_code == 401
        client.post("/api/v1/auth/login", json={"username": "admin", "password": "admin-password"})
        csrf = client.cookies.get("bb_csrf")
        client.post("/api/v1/resources/scan?network=false", headers={"X-CSRF-Token": csrf})
        _publish_map(client, csrf, protocol="modbus_rtu")
        created = client.post(
            "/api/v1/vms",
            headers={"X-CSRF-Token": csrf},
            json={
                "name": "deif",
                "protocol": "modbus_rtu",
                "map_version": "deif-gempac-v1",
                "read_resources": [{"resource_id": "serial:/dev/ttyUSB0"}],
                "config": {"reader": {"port": "/dev/ttyUSB0", "slave_id": 7, "address_offset": 1}},
            },
        )
        assert created.status_code == 200, created.text
        vm_id = created.json()["id"]
        assert client.post(f"/api/v1/vms/{vm_id}/start", headers={"X-CSRF-Token": csrf}).status_code == 200
        holding = [0] * 90
        holding[0] = 4321
        holding[6] = 5000
        coils = [False] * 32
        coils[0] = True
        batch = RawBatch(
            vm_id=vm_id,
            protocol=VmProtocol.MODBUS_RTU,
            map_version="deif-gempac-v1",
            seq_start=1,
            samples=[RawSample(seq=1, captured_at=datetime.now(timezone.utc), sources={"holding": holding, "coils": coils})],
        )
        headers = {"X-Worker-Token": client._transport.app.state.worker_tokens[vm_id]}  # type: ignore[attr-defined]
        ingested = client.post("/api/v1/internal/workers/batches", json=batch.model_dump(mode="json"), headers=headers)
        assert ingested.status_code == 200, ingested.text
        image = client.get("/api/v1/internal/scada/image", headers={"X-Scada-Token": "scada-test"})
        assert image.status_code == 200, image.text
        body = image.json()
        assert body["conflicts"] == []
        device = body["devices"][0]
        assert device["unit_id"] == 7
        assert device["vm_id"] == vm_id
        holding_block = next(block for block in device["blocks"] if block["fc"] == 3)
        assert holding_block["address"] == 1
        assert holding_block["values"][0] == 4321
        assert holding_block["values"][6] == 5000
        coil_block = next(block for block in device["blocks"] if block["fc"] == 1)
        assert coil_block["address"] == 16
        assert coil_block["values"][0] is True
        assert "Fgen" not in image.text
        reading = client.get(f"/api/v1/vms/{vm_id}/reading").json()
        parsed = {row["name"]: row["value"] for row in reading["analog"]}
        assert parsed["Fgen"] == 50
        assert client.delete(f"/api/v1/vms/{vm_id}", headers={"X-CSRF-Token": csrf}).status_code == 200
        assert client.get("/api/v1/internal/scada/image", headers={"X-Scada-Token": "scada-test"}).json()["devices"] == []
