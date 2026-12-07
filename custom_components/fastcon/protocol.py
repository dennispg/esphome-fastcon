"""FastCon (BRmesh) packet encoding.

A Python port of the ESPHome component's protocol code (components/fastcon:
protocol.cpp, utils.cpp and FastconController::generate_command). It has no Home
Assistant imports, so it can be used and tested on its own.

A packet is built in three layers:

1. An inner payload of 12 bytes, e.g. "set light 3 to this color".
2. A command: a 4-byte header (type, sequence number, key byte, checksum) in front of
   the inner payload. The header is XORed with a fixed key, the payload with the mesh key.
3. The radio payload: a preamble and address in front, a CRC behind, and the whole
   thing whitened. This is what goes out as manufacturer data in a BLE advertisement.
"""

from __future__ import annotations

from dataclasses import dataclass

# Company id of the manufacturer data that carries FastCon packets
MANUFACTURER_ID = 0xFFF0
# The most manufacturer data one advertisement holds next to its flags
MAX_PAYLOAD_SIZE = 24

DEFAULT_ENCRYPT_KEY = bytes((0x5E, 0x36, 0x7B, 0xC4))
DEFAULT_ADDRESS = bytes((0xC1, 0xC2, 0xC3))

INNER_SIZE = 12
MAX_LIGHT_DATA_SIZE = 6
COMMAND_TYPE_CONTROL = 5

_PREAMBLE = bytes((0x71, 0x0F, 0x55))
_WHITENING_SEED = 0x25
# The firmware whitens a buffer with this many empty bytes in front, then drops them
_WHITENING_SKIP = 0x0F


def _reverse_8(value: int) -> int:
    return int(f"{value:08b}"[::-1], 2)


def _reverse_16(value: int) -> int:
    return int(f"{value:016b}"[::-1], 2)


def _crc16(address: bytes, data: bytes) -> int:
    crc = 0xFFFF
    for byte in (*reversed(address), *(_reverse_8(b) for b in data)):
        crc ^= byte << 8
        for _ in range(4):
            tmp = (crc << 1) & 0xFFFF
            if crc & 0x8000:
                tmp ^= 0x1021
            crc = (tmp << 1) & 0xFFFF
            if tmp & 0x8000:
                crc ^= 0x1021
    return ~_reverse_16(crc) & 0xFFFF


def _whiten(data: bytes) -> bytes:
    """XOR data with the whitening stream. Applying it twice gives the input back."""
    seed = _WHITENING_SEED
    f0 = 1
    f4 = (seed >> 5) & 1
    f8 = (seed >> 4) & 1
    fc = (seed >> 3) & 1
    f10 = (seed >> 2) & 1
    f14 = (seed >> 1) & 1
    f18 = seed & 1

    out = bytearray()
    for index in range(_WHITENING_SKIP + len(data)):
        v8 = f14 ^ f8
        v4 = f10 ^ f4
        vx = f18 ^ fc
        v0 = vx ^ f0
        if index >= _WHITENING_SKIP:
            mask = (
                ((v8 ^ f18) << 7)
                | (v0 << 6)
                | (v4 << 5)
                | (v8 << 4)
                | (vx << 3)
                | (f10 << 2)
                | (f14 << 1)
                | f18
            )
            out.append(data[index - _WHITENING_SKIP] ^ mask)
        f0, f4, f8, fc, f10, f14, f18 = (
            v8 ^ f18,
            v0,
            v4,
            v8,
            v8 ^ fc,
            v0 ^ f10,
            v4 ^ f14,
        )
    return bytes(out)


def _radio_header(address: bytes) -> bytes:
    return bytes(_reverse_8(b) for b in (*_PREAMBLE, *reversed(address)))


def radio_payload(body: bytes, address: bytes = DEFAULT_ADDRESS) -> bytes:
    """Wrap a command body for the radio: preamble, address, CRC, whitening."""
    crc = _crc16(address, body)
    return _whiten(_radio_header(address) + body + crc.to_bytes(2, "little"))


def parse_mesh_key(value: str) -> bytes:
    """Turn a mesh key written as 8 hex characters into its 4 bytes."""
    text = value.replace(" ", "")
    if len(text) != 8:
        raise ValueError("The mesh key is 4 bytes, written as 8 hex characters")
    return bytes.fromhex(text)


def encode_command(
    mesh_key: bytes,
    sequence: int,
    light_id: int,
    inner: bytes,
    *,
    forward: bool = True,
    command_type: int = COMMAND_TYPE_CONTROL,
    safe_key: int | None = None,
) -> bytes:
    """Build the advertisement payload for one command.

    safe_key is the header's key byte, which is the mesh key's last byte unless given.
    """
    body = bytearray(4 + len(inner))
    body[0] = (
        ((light_id // 256) & 0x0F)
        | ((command_type & 0x07) << 4)
        | (0x80 if forward else 0)
    )
    body[1] = sequence & 0xFF
    body[2] = mesh_key[3] if safe_key is None else safe_key
    body[4:] = inner
    # Over everything but the checksum byte itself, before any XOR
    body[3] = sum(body) & 0xFF

    for index in range(4):
        body[index] ^= DEFAULT_ENCRYPT_KEY[index]
    for index in range(len(inner)):
        body[4 + index] ^= mesh_key[index & 3]

    return radio_payload(bytes(body))


@dataclass(frozen=True)
class DecodedCommand:
    """A command read back out of an advertisement payload."""

    command_type: int
    forward: bool
    sequence: int
    inner: bytes


def decode_command(mesh_key: bytes, payload: bytes) -> DecodedCommand | None:
    """Read a command back out of a payload, or None if it isn't one for this mesh."""
    header = _radio_header(DEFAULT_ADDRESS)
    if len(payload) < len(header) + 4 + 2:
        return None
    plain = _whiten(payload)
    if not plain.startswith(header):
        return None
    body = bytearray(plain[len(header) : -2])
    if int.from_bytes(plain[-2:], "little") != _crc16(DEFAULT_ADDRESS, bytes(body)):
        return None

    for index in range(4):
        body[index] ^= DEFAULT_ENCRYPT_KEY[index]
    for index in range(4, len(body)):
        body[index] ^= mesh_key[(index - 4) & 3]

    checksum = (sum(body) - body[3]) & 0xFF
    if body[3] != checksum or body[2] != mesh_key[3]:
        return None
    return DecodedCommand(
        command_type=(body[0] >> 4) & 0x07,
        forward=bool(body[0] & 0x80),
        sequence=body[1],
        inner=bytes(body[4:]),
    )


def single_control(light_id: int, light_data: bytes) -> bytes:
    """Inner payload that sets one bulb.

    light_data is 1 byte (on/off bit and 7-bit brightness, which leaves the bulb's
    color alone) or 6 bytes (the same, then blue, red, green, warm white, cold white).
    """
    if not 1 <= len(light_data) <= MAX_LIGHT_DATA_SIZE:
        raise ValueError(f"Light data is 1 to {MAX_LIGHT_DATA_SIZE} bytes")
    inner = bytearray(INNER_SIZE)
    inner[0] = 0x02 | ((len(light_data) + 1) << 4)
    inner[1] = light_id & 0xFF
    inner[2 : 2 + len(light_data)] = light_data
    return bytes(inner)


def group_control(group_id: int, light_data: bytes) -> bytes:
    """Inner payload that sets every bulb in a group (group 0 is every bulb)."""
    if not 1 <= len(light_data) <= MAX_LIGHT_DATA_SIZE:
        raise ValueError(f"Light data is 1 to {MAX_LIGHT_DATA_SIZE} bytes")
    inner = bytearray(INNER_SIZE)
    inner[0] = 0x03 | ((len(light_data) + 3) << 4)
    # Device type "light", little-endian
    inner[1] = 0x2A
    inner[2] = 0xA8
    inner[3] = group_id & 0xFF
    inner[4 : 4 + len(light_data)] = light_data
    return bytes(inner)


# Steps of a built-in effect: each is a bit set of the bulb's channels
SCENE_BLUE = 0x01
SCENE_RED = 0x02
SCENE_GREEN = 0x04
SCENE_WARM_WHITE = 0x08
SCENE_COLD_WHITE = 0x10
SCENE_MAX_STEPS = 9
SCENE_MAX_STEP = 0x1F


def group_scene(group_id: int, flash: bool, speed: int, steps: list[int]) -> bytes:
    """Inner payload that starts one of the bulbs' own effects on a group.

    flash jumps between the steps, otherwise they fade. speed is 1 to 100, higher is
    faster.
    """
    return _scene(0x0C, group_id, flash, speed, steps)


def light_scene(light_id: int, flash: bool, speed: int, steps: list[int]) -> bytes:
    """Inner payload that starts one of the bulbs' own effects on a single bulb.

    The same as for a group but for the low half of the first byte, as the app sends
    it: zentik-fr's esphome-brmesh quotes captures such as 88 01 01 42 03 01 05 04 06
    (bulb 1, six steps) in captures/analysis_effects.md.
    """
    return _scene(0x08, light_id, flash, speed, steps)


def _scene(kind: int, target: int, flash: bool, speed: int, steps: list[int]) -> bytes:
    if not 1 <= len(steps) <= SCENE_MAX_STEPS:
        raise ValueError(f"An effect has 1 to {SCENE_MAX_STEPS} steps")
    speed = max(1, min(100, speed))
    # In 1/64 s. The app's flash speed is 200 - 2*(slider-1); fade uses the slider
    # value directly, inverted here so higher is faster for both.
    ticks = 200 - 2 * (speed - 1) if flash else 101 - speed
    inner = bytearray(INNER_SIZE)
    inner[0] = kind | ((len(steps) + 2) << 4)
    inner[1] = target & 0xFF
    inner[2] = ticks
    inner[3 : 3 + len(steps)] = bytes(step & SCENE_MAX_STEP for step in steps)
    # The mode bit, and the "grayscale" bit the app always sets, on the first step
    inner[3] |= (0x80 if flash else 0x00) | 0x40
    return bytes(inner)


def set_group(light_id: int, group_id: int) -> bytes:
    """Inner payload that stores a group number in one bulb (0 takes it out)."""
    inner = bytearray(INNER_SIZE)
    inner[0] = 0x21
    inner[1] = light_id & 0xFF
    inner[2] = group_id & 0xFF
    return bytes(inner)


# ---- Pairing ----
#
# How a bulb joins a mesh. The exchange was worked out from the brMesh app by Zoft123
# (ha-esp-ble-bridge, whose pairing runs on real lamps) and captured byte by byte by
# AdysTech (br-mesh-controller); pull request 26 by clsferguson brought both to this
# project. What is sent here is built the way ha-esp-ble-bridge builds it. The decoders
# are also tested against two packets captured off the air, quoted in tofuweasel's fork.
# None of it has been tried on a bulb from this code yet.
#
# 1. The controller broadcasts a scan (type 0).
# 2. Bulbs answer with their identity (type 1): a device id, a device type and the key
#    they hold, unencrypted. A bulb that has been reset holds the default key. Bulbs
#    that are in a mesh answer too, with that mesh's key.
# 3. The controller sends a bulb its device id back with a light id and the mesh key
#    (type 2), encrypted with the key the bulb announced.
# 4. The bulb starts sending heartbeats (type 3) encrypted with the mesh key.
#
# What the controller sends is a normal radio payload. What a bulb sends is the bare
# command body, 16 bytes (the app also accepts 24): no preamble, address, CRC or
# whitening.

COMMAND_TYPE_SCAN = 0
COMMAND_TYPE_IDENTITY = 1
COMMAND_TYPE_ASSIGN = 2
COMMAND_TYPE_HEARTBEAT = 3

BULB_FRAME_SIZE = 16
_BULB_FRAME_SIZES = (16, 24)
IDENTITY_SIZE = 6
_HEARTBEAT_OPCODE = 0x04
# Frames of the app's extended protocol (light ids above 255, gateways), which needs
# a different reply that isn't implemented
_EXTENDED_PREFIX = bytes((0xA5, 0x5A))
_DEVICE_TYPE_GATEWAY = 43756
# How every radio payload starts once whitened: a command, ours or one a bulb relays
_RADIO_PREFIX = _whiten(_radio_header(DEFAULT_ADDRESS))


@dataclass(frozen=True)
class BulbIdentity:
    """What a bulb says about itself in answer to a scan."""

    device_id: bytes
    # The app's number for the kind of device, e.g. 43050 for an RGB + warm/cold bulb
    device_type: int
    # The key the bulb holds: the default key after a reset, otherwise its mesh's
    key: bytes

    @property
    def is_unpaired(self) -> bool:
        return self.key == DEFAULT_ENCRYPT_KEY


def _bulb_frame(frame: bytes) -> bytes | None:
    """The 16 bytes of a frame a bulb sent, or None for anything else."""
    if len(frame) not in _BULB_FRAME_SIZES:
        return None
    if frame.startswith((_EXTENDED_PREFIX, _RADIO_PREFIX)):
        return None
    return frame[:BULB_FRAME_SIZE]


def pairing_scan(sequence: int) -> bytes:
    """Payload that asks bulbs to identify themselves."""
    return encode_command(
        DEFAULT_ENCRYPT_KEY,
        sequence,
        0,
        bytes(INNER_SIZE),
        forward=False,
        command_type=COMMAND_TYPE_SCAN,
        safe_key=0xFF,
    )


def pairing_assign(
    sequence: int, bulb: BulbIdentity, light_id: int, mesh_key: bytes
) -> bytes:
    """Payload that gives a bulb a light id and the mesh key."""
    if len(bulb.device_id) != IDENTITY_SIZE or len(mesh_key) != 4:
        raise ValueError("A device id is 6 bytes and a mesh key 4")
    # The 1 is what the app sends there
    inner = bulb.device_id + bytes((light_id & 0xFF, 1)) + mesh_key
    return encode_command(
        bulb.key,
        sequence,
        light_id,
        inner,
        forward=False,
        command_type=COMMAND_TYPE_ASSIGN,
    )


def decode_identity(frame: bytes) -> BulbIdentity | None:
    """A bulb's answer to a scan, or None if frame isn't one that can be paired."""
    body = _bulb_frame(frame)
    if body is None:
        return None
    header = body[0] ^ DEFAULT_ENCRYPT_KEY[0]
    if (header >> 4) & 0x07 != COMMAND_TYPE_IDENTITY:
        return None
    device_type = int.from_bytes(body[10:12], "little")
    # The app's extended addressing, which isn't supported
    if header & 0x0F > 2 or device_type == _DEVICE_TYPE_GATEWAY:
        return None
    return BulbIdentity(bytes(body[4:10]), device_type, bytes(body[12:16]))


def decode_heartbeat(mesh_key: bytes, frame: bytes) -> int | None:
    """The light id in a heartbeat from a bulb of this mesh, or None.

    The checksum only works out under the right key, so another mesh's heartbeat is
    not taken for one of ours. A relayed control command is not a heartbeat either.
    """
    bulb_frame = _bulb_frame(frame)
    if bulb_frame is None:
        return None
    body = bytearray(bulb_frame)
    for index in range(4):
        body[index] ^= DEFAULT_ENCRYPT_KEY[index]
    for index in range(4, len(body)):
        body[index] ^= mesh_key[(index - 4) & 3]

    if (body[0] >> 4) & 0x07 != COMMAND_TYPE_HEARTBEAT or body[0] & 0x0F:
        return None
    if body[3] != (sum(body) - body[3]) & 0xFF:
        return None
    light_id = body[5]
    if body[4] & 0x0F != _HEARTBEAT_OPCODE or light_id == 0:
        return None
    return light_id


class CommandEncoder:
    """Builds commands for one mesh, numbering them as the firmware does."""

    def __init__(self, mesh_key: bytes, sequence: int = 0) -> None:
        if len(mesh_key) != 4:
            raise ValueError("The mesh key is 4 bytes")
        self._mesh_key = mesh_key
        self._sequence = sequence & 0xFF

    def _next_sequence(self) -> int:
        sequence = self._sequence
        self._sequence += 1
        if self._sequence >= 255:
            self._sequence = 1
        return sequence

    def single(self, light_id: int, light_data: bytes) -> bytes:
        """Payload that sets one bulb."""
        return encode_command(
            self._mesh_key,
            self._next_sequence(),
            light_id,
            single_control(light_id, light_data),
        )

    def group(self, group_id: int, light_data: bytes) -> bytes:
        """Payload that sets every bulb in a group."""
        return encode_command(
            self._mesh_key,
            self._next_sequence(),
            0,
            group_control(group_id, light_data),
        )

    def scene(self, group_id: int, flash: bool, speed: int, steps: list[int]) -> bytes:
        """Payload that starts a built-in effect on a group."""
        return encode_command(
            self._mesh_key,
            self._next_sequence(),
            0,
            group_scene(group_id, flash, speed, steps),
        )

    def light_scene(
        self, light_id: int, flash: bool, speed: int, steps: list[int]
    ) -> bytes:
        """Payload that starts a built-in effect on one bulb."""
        return encode_command(
            self._mesh_key,
            self._next_sequence(),
            light_id,
            light_scene(light_id, flash, speed, steps),
        )

    def pairing_scan(self) -> bytes:
        """Payload that asks bulbs without a mesh to identify themselves."""
        return pairing_scan(self._next_sequence())

    @property
    def mesh_key(self) -> bytes:
        return self._mesh_key

    def pairing_assign(self, bulb: BulbIdentity, light_id: int) -> bytes:
        """Payload that brings a bulb into the mesh."""
        return pairing_assign(self._next_sequence(), bulb, light_id, self._mesh_key)

    def heartbeat(self, frame: bytes) -> int | None:
        """The light id if frame is a heartbeat from a bulb of this mesh."""
        return decode_heartbeat(self._mesh_key, frame)

    def set_group(self, light_id: int, group_id: int) -> bytes:
        """Payload that stores a group number in one bulb. Not forwarded, as in the app."""
        return encode_command(
            self._mesh_key,
            self._next_sequence(),
            light_id,
            set_group(light_id, group_id),
            forward=False,
        )
