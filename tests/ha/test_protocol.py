"""The Python protocol port against packets produced by the firmware's own code.

The expected packets come from compiling components/fastcon/protocol.cpp and utils.cpp
natively, with FastconController::generate_command copied next to them, and printing
what they produce for these inputs.
"""

from __future__ import annotations

import pytest

from custom_components.fastcon.protocol import (
    MAX_PAYLOAD_SIZE,
    CommandEncoder,
    decode_command,
    encode_command,
    parse_mesh_key,
    single_control,
)

KEY = bytes.fromhex("12345678")
KEY2 = bytes.fromhex("a1b2c3d4")


def _inner(prefix: str) -> bytes:
    return bytes.fromhex(prefix).ljust(12, b"\x00")


# (mesh key, sequence, light id, inner payload, forward, packet from the firmware code)
FIRMWARE_PACKETS = [
    pytest.param(
        KEY,
        0,
        1,
        single_control(1, bytes.fromhex("ff1020300000")),
        True,
        "6db64368931ddd05db64f83d8da309f827dbe6613eb7d702",
        id="single, full color",
    ),
    pytest.param(
        KEY,
        7,
        3,
        single_control(3, bytes.fromhex("e4")),
        True,
        "6db64368931ddd02db26a83f96b329c827dbe6613eb7bd23",
        id="single, on at a brightness",
    ),
    pytest.param(
        KEY2,
        254,
        200,
        single_control(200, bytes.fromhex("00")),
        True,
        "6db64368931dddfb77f21b72e71f9a4eb27755e7ab1b8890",
        id="single, off",
    ),
    pytest.param(
        KEY2,
        100,
        17,
        single_control(17, bytes.fromhex("bf0000007f7f")),
        True,
        "6db64368931ddd6177364bab581f9a4ecd0855e7ab1bea0c",
        id="single, white",
    ),
    pytest.param(
        KEY,
        42,
        0,
        _inner("932aa805c00102030405"),
        True,
        "6db64368931ddd2fdbd51916dab6e9c925d8e2643eb76690",
        id="group, full color",
    ),
    pytest.param(
        KEY,
        1,
        9,
        _inner("210904"),
        False,
        "6db64368931d5d04db89ab3576b329c827dbe6613eb73236",
        id="write a group into a bulb (not forwarded)",
    ),
    pytest.param(
        KEY,
        9,
        0,
        _inner("5c0233420401"),
        True,
        "6db64368931ddd0cdb57d63e41f12dc927dbe6613eb7ae63",
        id="group effect",
    ),
]


@pytest.mark.parametrize(
    ("key", "sequence", "light_id", "inner", "forward", "packet"), FIRMWARE_PACKETS
)
def test_encode_matches_firmware(key, sequence, light_id, inner, forward, packet):
    payload = encode_command(key, sequence, light_id, inner, forward=forward)
    assert payload.hex() == packet
    assert len(payload) == MAX_PAYLOAD_SIZE


@pytest.mark.parametrize(
    ("key", "sequence", "light_id", "inner", "forward", "packet"), FIRMWARE_PACKETS
)
def test_decode_reads_firmware_packets(key, sequence, light_id, inner, forward, packet):
    command = decode_command(key, bytes.fromhex(packet))
    assert command is not None
    assert command.command_type == 5
    assert command.sequence == sequence
    assert command.forward is forward
    assert command.inner == inner


def test_decode_rejects_what_is_not_ours():
    packet = bytes.fromhex("6db64368931ddd05db64f83d8da309f827dbe6613eb7d702")
    # Another mesh's key
    assert decode_command(KEY2, packet) is None
    # A damaged packet
    damaged = bytearray(packet)
    damaged[10] ^= 0x01
    assert decode_command(KEY, bytes(damaged)) is None
    # Something else entirely
    assert decode_command(KEY, b"\x00" * 24) is None
    assert decode_command(KEY, b"") is None


def test_single_control_layout():
    assert single_control(3, bytes.fromhex("e4")).hex() == "2203e4000000000000000000"
    assert (
        single_control(1, bytes.fromhex("ff1020300000")).hex()
        == "7201ff102030000000000000"
    )
    with pytest.raises(ValueError):
        single_control(1, b"")
    with pytest.raises(ValueError):
        single_control(1, bytes(7))


def test_sequence_numbers_wrap_like_the_firmware():
    encoder = CommandEncoder(KEY, 253)
    sequences = [
        decode_command(KEY, encoder.single(1, b"\x00")).sequence for _ in range(4)
    ]
    # 255 is never used, and after the first pass neither is 0
    assert sequences == [253, 254, 1, 2]


def test_parse_mesh_key():
    assert parse_mesh_key("1A2b3c4D") == bytes.fromhex("1a2b3c4d")
    assert parse_mesh_key("1a 2b 3c 4d") == bytes.fromhex("1a2b3c4d")
    for bad in ("", "1a2b3c", "1a2b3c4d5e", "zzzzzzzz"):
        with pytest.raises(ValueError):
            parse_mesh_key(bad)
