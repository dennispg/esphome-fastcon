"""Pairing: the packet formats, and the search for new bulbs."""

from __future__ import annotations

import pytest
import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError

from custom_components.fastcon import pairing
from custom_components.fastcon.const import (
    CONF_KIND,
    CONF_LIGHT_ID,
    KIND_RGB,
)
from custom_components.fastcon.protocol import (
    DEFAULT_ENCRYPT_KEY,
    decode_command,
    decode_heartbeat,
    decode_identity,
    pairing_assign,
    pairing_scan,
)

from .conftest import BRIDGE, MESH_KEY, light_subentry, setup_mesh

# Two packets captured off the air, quoted in the tofuweasel fork of this repository
# (the manufacturer data after the company id). The first is from a bulb in pairing
# mode. The second is from a bulb in a mesh whose key is the app's "0236".
CAPTURED_IDENTITY = bytes.fromhex("4e6c5a05348e89b5e238a1a85e367bc4")
CAPTURED_HEARTBEAT = bytes.fromhex("6e50596344103332340a393930323336")
APP_KEY = b"0236"

KEY = bytes.fromhex(MESH_KEY)


def identity_frame(identity: bytes, sequence: int = 1) -> bytes:
    """What a bulb in pairing mode sends."""
    data = identity + bytes((0xA1, 0xA8)) + DEFAULT_ENCRYPT_KEY
    header = bytearray((0x10, sequence, 0x21, 0))
    header[3] = (sum(header) + sum(data)) & 0xFF
    return bytes(a ^ b for a, b in zip(header, DEFAULT_ENCRYPT_KEY)) + data


def heartbeat_frame(key: bytes, light_id: int, sequence: int = 1) -> bytes:
    """What a bulb in a mesh sends."""
    data = bytes((0x74, light_id, 0x00, 0x04, 0x04, 0x38, 0x0A, 0x0F, 0, 0, 0, 0))
    header = bytearray((0x30, sequence, light_id, 0))
    header[3] = (sum(header) + sum(data)) & 0xFF
    return bytes(a ^ b for a, b in zip(header, DEFAULT_ENCRYPT_KEY)) + bytes(
        byte ^ key[index & 3] for index, byte in enumerate(data)
    )


def test_the_captured_identity_is_read() -> None:
    assert decode_identity(CAPTURED_IDENTITY) == bytes.fromhex("348e89b5e238")
    # The helper above builds the same kind of frame
    assert identity_frame(bytes.fromhex("348e89b5e238"), 0x5A) == CAPTURED_IDENTITY


def test_the_captured_heartbeat_is_read() -> None:
    assert decode_heartbeat(APP_KEY, CAPTURED_HEARTBEAT) == 0x22
    assert heartbeat_frame(APP_KEY, 0x22, 0x66) == CAPTURED_HEARTBEAT


def test_frames_that_are_not_what_they_seem() -> None:
    # Another mesh's heartbeat
    assert decode_heartbeat(KEY, CAPTURED_HEARTBEAT) is None
    # An identity is not a heartbeat, and the other way round
    assert decode_heartbeat(APP_KEY, CAPTURED_IDENTITY) is None
    assert decode_identity(CAPTURED_HEARTBEAT) is None
    # Damaged
    damaged = bytearray(CAPTURED_IDENTITY)
    damaged[5] ^= 0x01
    assert decode_identity(bytes(damaged)) is None
    # A relayed control command for light 3 (opcode 2) is no proof of a bulb
    relayed = bytearray(heartbeat_frame(KEY, 3))
    relayed[4] ^= 0x74 ^ 0x22
    relayed[3] ^= (0x74 - 0x22) & 0xFF  # not a valid checksum either way
    assert decode_heartbeat(KEY, bytes(relayed)) is None
    # The wrong size
    assert decode_identity(CAPTURED_IDENTITY[:-1]) is None
    assert decode_heartbeat(APP_KEY, CAPTURED_HEARTBEAT + b"\x00") is None


def test_assign_carries_identity_light_id_group_and_key() -> None:
    identity = bytes.fromhex("348e89b5e238")
    payload = pairing_assign(9, identity, 5, KEY)
    assert len(payload) == 24
    # It is encrypted with the default key, which is all a new bulb has
    command = decode_command(DEFAULT_ENCRYPT_KEY, payload)
    assert command is not None
    assert command.command_type == 2
    assert command.forward is False
    assert command.sequence == 9
    assert command.inner == identity + bytes((5, 1)) + KEY

    with pytest.raises(ValueError):
        pairing_assign(9, b"short", 5, KEY)


def test_scan_is_a_full_size_payload() -> None:
    assert len(pairing_scan(1)) == 24
    assert pairing_scan(1) != pairing_scan(2)


class FakeBulbs:
    """Bulbs in pairing mode, behind a stand-in for a listening radio bridge."""

    def __init__(self, hass: HomeAssistant, identities: list[bytes]) -> None:
        self.hass = hass
        # identity -> the light id and key it was given (None until then)
        self.bulbs: dict[bytes, tuple[int, bytes] | None] = dict.fromkeys(identities)
        # Bulbs that take their id and key but are never heard from again
        self.silent: set[bytes] = set()
        self.listened: list[int] = []
        self.scans = 0
        hass.services.async_register(
            "esphome",
            f"{BRIDGE}_fastcon_send_raw",
            self._send_raw,
            vol.Schema({vol.Required("key"): int, vol.Required("data"): str}),
        )
        hass.services.async_register(
            "esphome",
            f"{BRIDGE}_fastcon_listen",
            self._listen,
            vol.Schema({vol.Required("seconds"): int}),
        )

    async def _listen(self, call: ServiceCall) -> None:
        self.listened.append(call.data["seconds"])

    def _hear(self, mac: str, frame: bytes) -> None:
        self.hass.bus.async_fire(
            "esphome.fastcon_advertisement",
            {"device_id": "abc", "mac": mac, "rssi": "-60", "data": frame.hex()},
        )

    async def _send_raw(self, call: ServiceCall) -> None:
        payload = bytes.fromhex(call.data["data"])
        command = decode_command(DEFAULT_ENCRYPT_KEY, payload)
        if command is None:
            # A scan: every bulb without a mesh answers
            self.scans += 1
            for number, (identity, given) in enumerate(self.bulbs.items()):
                if given is None:
                    self._hear(f"AA:00:00:00:00:{number:02X}", identity_frame(identity))
            return
        assert command.command_type == 2
        identity = command.inner[:6]
        if identity in self.bulbs:
            light_id, key = command.inner[6], command.inner[8:12]
            self.bulbs[identity] = (light_id, key)
            if identity not in self.silent:
                self._hear("AA:00:00:00:00:FF", heartbeat_frame(key, light_id))


@pytest.fixture
def fast_pairing(monkeypatch):
    monkeypatch.setattr(pairing, "DURATION", 0.3)
    monkeypatch.setattr(pairing, "INTERVAL", 0.01)


ONE = bytes.fromhex("0102030405a1")
TWO = bytes.fromhex("0102030405a2")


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
    bulbs = FakeBulbs(hass, [ONE, TWO])
    # Light 1 exists already, so the new bulbs get 2 and 3
    entry = await setup_mesh(hass, light_subentry(1))

    result = await run_pairing(hass, entry)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "found"
    assert result["description_placeholders"] == {"found": "2", "confirmed": "2"}
    assert bulbs.listened == [1]
    assert bulbs.scans > 0
    # Each bulb got its own light id, and this mesh's key
    assert sorted(bulbs.bulbs.values()) == [(2, KEY), (3, KEY)]

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"bulbs": ["2", "3"], CONF_KIND: KIND_RGB}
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
    assert added["2"].data == {CONF_LIGHT_ID: 2, CONF_KIND: KIND_RGB}
    assert hass.states.get("light.light_2") is not None
    assert hass.states.get("light.light_3") is not None


async def test_a_bulb_that_never_answers_is_offered_but_not_picked(
    hass: HomeAssistant, fast_pairing
) -> None:
    bulbs = FakeBulbs(hass, [ONE, TWO])
    bulbs.silent.add(TWO)
    entry = await setup_mesh(hass)

    result = await run_pairing(hass, entry)
    assert result["description_placeholders"] == {"found": "2", "confirmed": "1"}
    # Only the bulb that answered is picked to begin with
    assert result["data_schema"]({CONF_KIND: KIND_RGB})["bulbs"] == ["1"]
    options = result["data_schema"].schema["bulbs"].config["options"]
    assert "no answer" not in options[0]["label"]
    assert "no answer" in options[1]["label"]

    # Left as suggested: only the confirmed bulb is added
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"bulbs": ["1"], CONF_KIND: KIND_RGB}
    )
    await hass.async_block_till_done()
    assert [subentry.unique_id for subentry in entry.subentries.values()] == ["1"]


async def test_pairing_with_no_bulbs_around(hass: HomeAssistant, fast_pairing) -> None:
    FakeBulbs(hass, [])
    entry = await setup_mesh(hass)
    result = await run_pairing(hass, entry)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_bulbs_found"


async def test_other_meshes_heartbeats_confirm_nothing(
    hass: HomeAssistant, fast_pairing
) -> None:
    bulbs = FakeBulbs(hass, [ONE])
    bulbs.silent.add(ONE)
    entry = await setup_mesh(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "pair"}
    )
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    # A neighbor's bulb that happens to be light 1 in its own mesh
    for _ in range(5):
        bulbs._hear("BB:00:00:00:00:01", heartbeat_frame(APP_KEY, 1))
        await hass.async_block_till_done()
    await hass.async_block_till_done(wait_background_tasks=True)
    result = await hass.config_entries.options.async_configure(result["flow_id"])

    assert result["description_placeholders"] == {"found": "1", "confirmed": "0"}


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
