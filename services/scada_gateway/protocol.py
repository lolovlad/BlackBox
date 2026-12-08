"""Modbus TCP MBAP framing for the SCADA proxy.

Only read function codes 1, 2, 3 and 4 are answered. Writes are rejected:
the black box publishes the machine image and does not drive outputs.
"""

from __future__ import annotations

import asyncio
import struct

from services.scada_gateway.bank import RegisterBank


ILLEGAL_FUNCTION = 1
ILLEGAL_DATA_VALUE = 3


def pack_bits(values: list) -> bytes:
    packed = bytearray((len(values) + 7) // 8)
    for index, value in enumerate(values):
        if value:
            packed[index // 8] |= 1 << (index % 8)
    return bytes(packed)


def exception_pdu(function: int, code: int) -> bytes:
    return bytes((function | 0x80, code & 0xFF))


def handle_pdu(bank: RegisterBank, unit_id: int, pdu: bytes) -> bytes | None:
    if not pdu:
        return None
    function = pdu[0]
    if function not in {1, 2, 3, 4}:
        return exception_pdu(function, ILLEGAL_FUNCTION)
    if len(pdu) != 5:
        return exception_pdu(function, ILLEGAL_DATA_VALUE)
    address, count = struct.unpack(">HH", pdu[1:5])
    max_count = 2000 if function in {1, 2} else 125
    if count < 1 or count > max_count:
        return exception_pdu(function, ILLEGAL_DATA_VALUE)
    if address + count > 0x10000:
        return exception_pdu(function, 2)
    result = bank.read(unit_id, function, address, count)
    if isinstance(result, int):
        return exception_pdu(function, result)
    if function in {1, 2}:
        payload = pack_bits(result)
        return bytes((function, len(payload))) + payload
    payload = struct.pack(">" + "H" * len(result), *[int(value) & 0xFFFF for value in result])
    return bytes((function, len(payload))) + payload


async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, bank: RegisterBank, *, idle_sec: float = 120.0) -> None:
    try:
        while True:
            header = await asyncio.wait_for(reader.readexactly(7), timeout=idle_sec)
            transaction_id, protocol_id, length, unit_id = struct.unpack(">HHHB", header)
            if length < 2 or length > 253:
                break
            pdu = await asyncio.wait_for(reader.readexactly(length - 1), timeout=5)
            if protocol_id != 0:
                continue
            response = handle_pdu(bank, unit_id, pdu)
            if response is None:
                continue
            writer.write(struct.pack(">HHHB", transaction_id, 0, len(response) + 1, unit_id) + response)
            await writer.drain()
    except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionResetError, BrokenPipeError, OSError):
        return
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except (ConnectionError, OSError, RuntimeError):
            return
