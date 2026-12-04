"""Pairing: the packet formats, and the search for new bulbs."""

from __future__ import annotations

import pytest
import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError

from custom_components.fastcon.const import (
    CONF_KIND,
    CONF_LIGHT_ID,
    KIND_RGB,
    KIND_RGB_CCT,
    KIND_RGB_WHITE,
)
from custom_components.fastcon.protocol import (
    DEFAULT_ENCRYPT_KEY,
    BulbIdentity,
    decode_command,
    decode_heartbeat,
    decode_identity,
    encode_command,
    pairing_assign,
    pairing_scan,
    single_control,
)

from .conftest import (
    BRIDGE,
    MESH_KEY,
    SEND_RAW_SCHEMA,
    fire_sent,
    light_subentry,
    setup_mesh,
)

# Two packets captured off the air, quoted in the tofuweasel fork of this repository
# (the manufacturer data after the company id). The first is from a bulb in pairing
# mode. The second is from a bulb in a mesh whose key is the app's "0236".
CAPTURED_IDENTITY = bytes.fromhex("4e6c5a05348e89b5e238a1a85e367bc4")
CAPTURED_HEARTBEAT = bytes.fromhex("6e50596344103332340a393930323336")
APP_KEY = b"0236"

KEY = bytes.fromhex(MESH_KEY)
TYPE_RGB_CCT = 43050
TYPE_RGBW = 43169
TYPE_RGB = 43168
TYPE_GATEWAY = 43756


def identity_frame(
    device_id: bytes,
    device_type: int = TYPE_RGB_CCT,
    key: bytes = DEFAULT_ENCRYPT_KEY,
    sequence: int = 1,
) -> bytes:
    """What a bulb answers to a scan."""
    data = device_id + device_type.to_bytes(2, "little") + key
    header = bytearray((0x10, sequence, 0x21, 0))
    header[3] = (sum(header) + sum(data)) & 0xFF
    return bytes(a ^ b for a, b in zip(header, DEFAULT_ENCRYPT_KEY)) + data


def heartbeat_frame(
    key: bytes, light_id: int, sequence: int = 1, opcode: int = 0x74
) -> bytes:
    """What a bulb in a mesh sends."""
    data = bytes((opcode, light_id, 0x00, 0x04, 0x04, 0x38, 0x0A, 0x0F, 0, 0, 0, 0))
    header = bytearray((0x30, sequence, light_id, 0))
    header[3] = (sum(header) + sum(data)) & 0xFF
    return bytes(a ^ b for a, b in zip(header, DEFAULT_ENCRYPT_KEY)) + bytes(
        byte ^ key[index & 3] for index, byte in enumerate(data)
    )


def test_the_captured_identity_is_read() -> None:
    bulb = decode_identity(CAPTURED_IDENTITY)
    assert bulb == BulbIdentity(
        bytes.fromhex("348e89b5e238"), TYPE_RGBW, DEFAULT_ENCRYPT_KEY
    )
    assert bulb.is_unpaired
    # The helper above builds the same kind of frame
    assert (
        identity_frame(bytes.fromhex("348e89b5e238"), TYPE_RGBW, sequence=0x5A)
        == CAPTURED_IDENTITY
    )


def test_the_captured_heartbeat_is_read() -> None:
    assert decode_heartbeat(APP_KEY, CAPTURED_HEARTBEAT) == 0x22
    assert heartbeat_frame(APP_KEY, 0x22, 0x66) == CAPTURED_HEARTBEAT


def test_a_bulb_in_a_mesh_says_so() -> None:
    bulb = decode_identity(identity_frame(bytes(6), key=APP_KEY))
    assert bulb is not None
    assert bulb.key == APP_KEY
    assert not bulb.is_unpaired


def test_frames_may_be_24_bytes() -> None:
    # The app accepts both sizes; what counts is the first 16 bytes
    assert decode_identity(CAPTURED_IDENTITY + bytes(8)) == decode_identity(
        CAPTURED_IDENTITY
    )
    assert decode_heartbeat(APP_KEY, CAPTURED_HEARTBEAT + bytes(8)) == 0x22


def test_frames_that_are_not_what_they_seem() -> None:
    # Another mesh's heartbeat: the checksum doesn't work out under our key
    assert decode_heartbeat(KEY, CAPTURED_HEARTBEAT) is None
    # An identity is not a heartbeat, and the other way round
    assert decode_heartbeat(APP_KEY, CAPTURED_IDENTITY) is None
    assert decode_identity(CAPTURED_HEARTBEAT) is None
    # A frame with a valid checksum under our key, but a control opcode
    assert decode_heartbeat(KEY, heartbeat_frame(KEY, 3)) == 3
    assert decode_heartbeat(KEY, heartbeat_frame(KEY, 3, opcode=0x22)) is None
    # The wrong size
    assert decode_identity(CAPTURED_IDENTITY[:-1]) is None
    assert decode_heartbeat(APP_KEY, CAPTURED_HEARTBEAT + b"\x00") is None
    # The app's extended protocol, and gateways, need a reply that isn't implemented
    assert decode_identity(bytes((0xA5, 0x5A)) + bytes(22)) is None
    assert decode_identity(identity_frame(bytes(6), TYPE_GATEWAY)) is None


def test_commands_are_never_taken_for_bulb_frames() -> None:
    # Every command on the air, ours or one a bulb relays, starts with these bytes
    # (ha-esp-ble-bridge skips them by the same prefix)
    command = encode_command(KEY, 1, 3, single_control(3, b"\xff"))
    assert command.hex().startswith("6db64368931d")
    assert decode_identity(command) is None
    assert decode_heartbeat(KEY, command) is None
    assert decode_identity(pairing_scan(1)) is None


def test_assign_carries_device_id_light_id_and_key() -> None:
    bulb = BulbIdentity(bytes.fromhex("348e89b5e238"), TYPE_RGBW, DEFAULT_ENCRYPT_KEY)
    payload = pairing_assign(9, bulb, 5, KEY)
    assert len(payload) == 24
    # It is encrypted with the key the bulb announced: after a reset, the default one
    command = decode_command(DEFAULT_ENCRYPT_KEY, payload)
    assert command is not None
    assert command.command_type == 2
    assert command.forward is False
    assert command.sequence == 9
    assert command.inner == bulb.device_id + bytes((5, 1)) + KEY

    # A bulb that announced another key gets its reply under that key
    other = BulbIdentity(bulb.device_id, TYPE_RGBW, APP_KEY)
    assert decode_command(DEFAULT_ENCRYPT_KEY, pairing_assign(9, other, 5, KEY)) is None
    assert decode_command(APP_KEY, pairing_assign(9, other, 5, KEY)) is not None

    with pytest.raises(ValueError):
        pairing_assign(9, BulbIdentity(b"short", TYPE_RGBW, APP_KEY), 5, KEY)


def test_scan_is_a_full_size_payload() -> None:
    assert len(pairing_scan(1)) == 24
    assert pairing_scan(1) != pairing_scan(2)


class FakeBulbs:
    """Reset bulbs, behind a stand-in for a listening radio bridge."""

    def __init__(self, hass: HomeAssistant, bulbs: dict[bytes, int]) -> None:
        self.hass = hass
        # device id -> device type
        self.types = bulbs
        # device id -> the light id and key it was given
        self.given: dict[bytes, tuple[int, bytes]] = {}
        # Bulbs that take their id and key but are never heard from again
        self.silent: set[bytes] = set()
        # Bulbs in some other mesh, which answer scans too: device id -> their key
        self.foreign: dict[bytes, bytes] = {}
        # Bulbs of this mesh that Home Assistant doesn't know: device id -> light id
        self.strangers: dict[bytes, int] = {}
        # The name the listening device reports
        self.device = BRIDGE.replace("_", "-")
        self.listened: list[int] = []
        self.scans = 0
        self.keys: set[int] = set()
        # Everything that was sent: (queue key, payload)
        self.payloads: list[tuple[int, bytes]] = []
        hass.services.async_register(
            "esphome",
            f"{BRIDGE}_fastcon_send_raw",
            self._send_raw,
            SEND_RAW_SCHEMA,
        )
        hass.services.async_register(
            "esphome",
            f"{BRIDGE}_fastcon_listen",
            self._listen,
            vol.Schema({vol.Required("seconds"): int}),
        )

    async def _listen(self, call: ServiceCall) -> None:
        self.listened.append(call.data["seconds"])

    def hear(self, mac: str, frame: bytes) -> None:
        self.hass.bus.async_fire(
            "esphome.fastcon_advertisement",
            {
                "device_id": "abc",
                "device": self.device,
                "mac": mac,
                "rssi": "-60",
                "data": frame.hex(),
            },
        )

    async def _send_raw(self, call: ServiceCall) -> None:
        fire_sent(self.hass, call.data["key"], call.data["seq"])
        self.keys.add(call.data["key"])
        payload = bytes.fromhex(call.data["data"])
        self.payloads.append((call.data["key"], payload))
        command = decode_command(DEFAULT_ENCRYPT_KEY, payload)
        if command is None:
            # A scan: every bulb answers, the ones in a mesh too
            self.scans += 1
            for number, (device_id, device_type) in enumerate(self.types.items()):
                if device_id not in self.given:
                    self.hear(
                        f"AA:00:00:00:00:{number:02X}",
                        identity_frame(device_id, device_type),
                    )
            for device_id, key in self.foreign.items():
                self.hear("CC:00:00:00:00:01", identity_frame(device_id, key=key))
            # Bulbs in a mesh also say who they are from time to time
            for light_id in self.strangers.values():
                self.hear("DD:00:00:00:00:01", heartbeat_frame(KEY, light_id))
            return
        assert command.command_type == 2
        device_id = command.inner[:6]
        assert device_id in self.types, "only reset bulbs may be given a key"
        light_id, key = command.inner[6], command.inner[8:12]
        self.given[device_id] = (light_id, key)
        if device_id not in self.silent:
            self.hear("AA:00:00:00:00:FF", heartbeat_frame(key, light_id))


ONE = bytes.fromhex("0102030405a1")
TWO = bytes.fromhex("0102030405a2")
THEIRS = bytes.fromhex("0102030405ff")


async def run_pairing(hass: HomeAssistant, entry) -> dict:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "pair"}
    )
    if result["type"] is not FlowResultType.FORM:
        return result
    assert result["step_id"] == "pair"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    if result["type"] is not FlowResultType.SHOW_PROGRESS:
        # The search was over before there was anything to show
        return result
    await hass.async_block_till_done(wait_background_tasks=True)
    return await hass.config_entries.options.async_configure(result["flow_id"])


async def test_pairing_finds_keys_and_adds_bulbs(
    hass: HomeAssistant, fast_pairing
) -> None:
    bulbs = FakeBulbs(hass, {ONE: TYPE_RGB_CCT, TWO: TYPE_RGB})
    # Light 1 exists already, so the new bulbs get 2 and 3
    entry = await setup_mesh(hass, light_subentry(1))

    result = await run_pairing(hass, entry)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "found"
    assert result["description_placeholders"] == {
        "found": "2",
        "confirmed": "2",
        "other_mesh_note": "",
    }
    assert bulbs.listened == [1]
    assert bulbs.scans > 0
    # Each bulb got its own light id, and this mesh's key
    assert bulbs.given == {ONE: (2, KEY), TWO: (3, KEY)}
    # Scans and the answers to each bulb use separate queue slots on the bridge
    assert len(bulbs.keys) == 9

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"bulbs": ["2", "3"]}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY

    added = {
        subentry.unique_id: subentry
        for subentry in entry.subentries.values()
        if subentry.unique_id != "1"
    }
    assert set(added) == {"2", "3"}
    assert added["2"].title == "Light 2"
    # Each light gets the bulb type its bulb reported
    assert added["2"].data == {CONF_LIGHT_ID: 2, CONF_KIND: KIND_RGB_CCT}
    assert added["3"].data == {CONF_LIGHT_ID: 3, CONF_KIND: KIND_RGB}
    assert hass.states.get("light.light_2") is not None
    assert hass.states.get("light.light_3") is not None


async def test_a_bulb_that_never_answers_is_offered_but_not_picked(
    hass: HomeAssistant, fast_pairing
) -> None:
    # The second bulb reports a type the table doesn't have
    bulbs = FakeBulbs(hass, {ONE: TYPE_RGBW, TWO: 12345})
    bulbs.silent.add(TWO)
    entry = await setup_mesh(hass)

    result = await run_pairing(hass, entry)
    assert result["description_placeholders"]["found"] == "2"
    assert result["description_placeholders"]["confirmed"] == "1"
    # Only the bulb that answered is picked to begin with
    assert result["data_schema"]({})["bulbs"] == ["1"]
    options = result["data_schema"].schema["bulbs"].config["options"]
    assert options[0]["label"] == "Light 1 (AA:00:00:00:00:00)"
    assert options[1]["label"] == (
        "Light 2 (AA:00:00:00:00:01, unknown type 12345, no answer)"
    )

    # Picked anyway: an unknown type is taken to be the most capable kind
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"bulbs": ["1", "2"]}
    )
    await hass.async_block_till_done()
    kinds = {
        subentry.unique_id: subentry.data[CONF_KIND]
        for subentry in entry.subentries.values()
    }
    assert kinds == {"1": KIND_RGB_WHITE, "2": KIND_RGB_CCT}


async def test_pairing_with_no_bulbs_around(hass: HomeAssistant, fast_pairing) -> None:
    FakeBulbs(hass, {})
    entry = await setup_mesh(hass)
    result = await run_pairing(hass, entry)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_bulbs_found"


async def test_bulbs_in_a_mesh_are_left_alone(
    hass: HomeAssistant, fast_pairing
) -> None:
    bulbs = FakeBulbs(hass, {ONE: TYPE_RGB_CCT})
    # A neighbor's bulb, and one of this mesh's own: both answer the scan
    bulbs.foreign = {THEIRS: APP_KEY, TWO: KEY}
    entry = await setup_mesh(hass)

    result = await run_pairing(hass, entry)
    # FakeBulbs fails the test if anything but the reset bulb is given a key
    assert bulbs.given == {ONE: (1, KEY)}
    placeholders = result["description_placeholders"]
    assert (placeholders["found"], placeholders["confirmed"]) == ("1", "1")
    # This mesh's own bulb isn't counted as somebody else's
    assert placeholders["other_mesh_note"].strip().startswith("One other bulb ")


async def test_only_bulbs_of_other_meshes_around(
    hass: HomeAssistant, fast_pairing
) -> None:
    bulbs = FakeBulbs(hass, {})
    bulbs.foreign = {THEIRS: APP_KEY}
    entry = await setup_mesh(hass)

    result = await run_pairing(hass, entry)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "only_other_meshes"
    assert result["description_placeholders"] == {"other_mesh": "1"}


async def test_other_meshes_heartbeats_confirm_nothing(
    hass: HomeAssistant, fast_pairing
) -> None:
    bulbs = FakeBulbs(hass, {ONE: TYPE_RGB_CCT})
    bulbs.silent.add(ONE)
    entry = await setup_mesh(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "pair"}
    )
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    # A neighbor's bulb that happens to be light 1 in its own mesh
    for _ in range(5):
        bulbs.hear("BB:00:00:00:00:01", heartbeat_frame(APP_KEY, 1))
        await hass.async_block_till_done()
    await hass.async_block_till_done(wait_background_tasks=True)
    result = await hass.config_entries.options.async_configure(result["flow_id"])

    assert result["description_placeholders"]["found"] == "1"
    assert result["description_placeholders"]["confirmed"] == "0"


async def test_pairing_needs_a_bridge_that_listens(hass: HomeAssistant, bridge) -> None:
    entry = await setup_mesh(hass)
    result = await run_pairing(hass, entry)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "listen_unsupported"


async def test_pairing_stops_when_the_bridge_fails(
    hass: HomeAssistant, bridge, fast_pairing
) -> None:
    async def fail(call: ServiceCall) -> None:
        raise HomeAssistantError("device is offline")

    hass.services.async_register("esphome", f"{BRIDGE}_fastcon_listen", fail)
    entry = await setup_mesh(hass)
    result = await run_pairing(hass, entry)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "search_failed"
