"""The checksum of a packet. simple485-remastered-micro checks the same values in its own tests."""

from __future__ import annotations

import pytest

from src.simple485_remastered.protocol import CRC_START, update_crc
from tests.test_priority_broadcast import decode, packet

#: (source, destination, transaction ID, payload) and the whole packet.
PACKETS = [
    ((0, 3, 7, "0b"), "0a0a0a0103000701020f4b03f814040a0a"),
    ((0, 255, 0, "1501fe"), "0a0a0a01ff000003021ea50fe1f01e035a10040a0a"),
]

#: Payloads from 3 to 0 with transaction ID 7, whose CRC has bytes that also mean something else in a packet.
CRC_WITH_CONTROL_CHARACTERS = {
    "007a": 0x0052,
    "0168": 0x0110,
    "006b": 0x0242,
    "0179": 0x0300,
    "0058": 0x0472,
    "0069": 0x2200,
    "004a": 0x3601,
    "002f": 0x0A02,
    "000c": 0x1E03,
    "00e5": 0x7204,
}

FOOTER_LENGTH = len(b"\x04\n\n")


def test_check_value_of_crc_16_ccitt_false() -> None:
    assert update_crc(CRC_START, b"123456789") == 0x29B1
    assert update_crc(update_crc(CRC_START, b"1234"), b"56789") == 0x29B1


@pytest.mark.parametrize(("fields", "expected"), PACKETS)
def test_packet_on_the_wire(fields: tuple[int, int, int, str], expected: str) -> None:
    source, destination, transaction_id, payload = fields

    assert packet(source, destination, bytes.fromhex(payload), transaction_id).hex() == expected
    (message,) = decode(bytes.fromhex(expected), address=3)
    assert (message.src_address, message.transaction_id, message.payload.hex()) == (source, transaction_id, payload)


@pytest.mark.parametrize(("payload", "crc"), CRC_WITH_CONTROL_CHARACTERS.items())
def test_crc_bytes_may_equal_control_characters(payload: str, crc: int) -> None:
    data = packet(3, 0, bytes.fromhex(payload), 7)

    assert data[-FOOTER_LENGTH - 2 : -FOOTER_LENGTH] == crc.to_bytes(2, "big")
    assert [message.payload.hex() for message in decode(data * 2, address=0)] == [payload] * 2


def test_wrong_crc_does_not_cost_the_next_packet() -> None:
    good = packet(0, 3, b"\x0b", 7)
    # Its low byte looks like the start of a packet.
    broken = good[: -FOOTER_LENGTH - 2] + b"\xff\x01"

    assert [message.payload for message in decode(broken + good, address=3)] == [b"\x0b"]


@pytest.mark.parametrize("payload", [b"\x0b", bytes(range(256))[1:]])
def test_any_changed_byte_is_noticed(payload: bytes) -> None:
    good = packet(0, 3, payload, 7)
    assert len(decode(good, address=3)) == 1
    first, last = good.index(b"\x01"), len(good) - FOOTER_LENGTH

    for position in range(first, last):
        for change in (0x01, 0x80, 0x11, 0xFF):
            damaged = bytearray(good)
            damaged[position] ^= change
            assert decode(bytes(damaged), address=3) == []


def test_transaction_id_is_protected() -> None:
    good = bytearray(packet(0, 3, b"\x0b", 7))
    assert len(decode(bytes(good), address=3)) == 1
    good[good.index(b"\x01") + 3] = 8

    assert decode(bytes(good), address=3) == []
