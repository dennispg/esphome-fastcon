"""Fixtures for the Home Assistant integration tests."""

from __future__ import annotations

import pytest
import voluptuous as vol
from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import HomeAssistant, ServiceCall
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.fastcon import pairing
from custom_components.fastcon.const import (
    CONF_BRIDGE,
    CONF_EFFECTS,
    CONF_GROUP_ID,
    CONF_KIND,
    CONF_LIGHT_ID,
    CONF_MEMBERS,
    CONF_MESH_KEY,
    DOMAIN,
    KIND_RGB_CCT,
    MIN_BRIDGE_PROTOCOL,
    SUBENTRY_GROUP,
    SUBENTRY_LIGHT,
)
from custom_components.fastcon.protocol import DecodedCommand, decode_command

MESH_KEY = "12345678"
BRIDGE = "fastcon_bridge"
SEND_RAW = f"{BRIDGE}_fastcon_send_raw"
# The arguments of the firmware's fastcon_send_raw action
SEND_RAW_SCHEMA = vol.Schema(
    {vol.Required("key"): int, vol.Required("data"): str, vol.Required("seq"): int}
)


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Let Home Assistant load the integration from custom_components."""


class FakeBridge:
    """Stands in for the ESPHome device: records what it is asked to send."""

    def __init__(self) -> None:
        self.calls: list[ServiceCall] = []
        # What the device reports for each payload: "sent", "dropped", or None to
        # report nothing (a test then fires the reports itself)
        self.reports: str | None = "sent"

    def commands(self) -> list[tuple[int, DecodedCommand]]:
        """Each send as (queue key, decoded command)."""
        decoded = []
        for call in self.calls:
            command = decode_command(
                bytes.fromhex(MESH_KEY), bytes.fromhex(call.data["data"])
            )
            assert command is not None
            decoded.append((call.data["key"], command))
        return decoded

    def sent(self) -> list[tuple[int, str]]:
        """Each send as (queue key, inner payload without its padding, as hex)."""
        return [
            (key, command.inner.rstrip(b"\x00").hex())
            for key, command in self.commands()
        ]

    def light_data(self) -> list[str]:
        """The light data of each single-bulb command, as hex."""
        result = []
        for _, command in self.commands():
            length = (command.inner[0] >> 4) - 1
            result.append(command.inner[2 : 2 + length].hex())
        return result


def register_bridge(hass: HomeAssistant, name: str = BRIDGE) -> FakeBridge:
    """Register the action an ESPHome radio bridge would offer."""
    bridge = FakeBridge()

    async def send_raw(call: ServiceCall) -> None:
        bridge.calls.append(call)
        if bridge.reports is not None:
            fire_sent(hass, call.data["key"], call.data["seq"], bridge.reports, name)

    hass.services.async_register(
        "esphome", f"{name}_fastcon_send_raw", send_raw, SEND_RAW_SCHEMA
    )
    return bridge


def fire_sent(
    hass: HomeAssistant,
    key: int,
    seq: int,
    result: str = "sent",
    name: str = BRIDGE,
    protocol: int | None = MIN_BRIDGE_PROTOCOL,
) -> None:
    """The device's report on one payload. It names itself with hyphens."""
    hass.bus.async_fire(
        "esphome.fastcon_sent",
        {
            "device": name.replace("_", "-"),
            "key": str(key),
            "seq": str(seq),
            "result": result,
            **({} if protocol is None else {"protocol": str(protocol)}),
        },
    )


class FakeEsphomeDevice:
    """What the ESPHome integration keeps for a device: whether it is connected."""

    def __init__(self, hass: HomeAssistant, name: str = BRIDGE) -> None:
        self.available = True
        self._subscribers: set = set()
        entry = MockConfigEntry(
            domain="esphome", data={"device_name": name.replace("_", "-")}
        )
        entry.add_to_hass(hass)
        entry.runtime_data = self
        self.entry = entry

    def async_subscribe_device_updated(self, callback_):
        self._subscribers.add(callback_)
        return lambda: self._subscribers.remove(callback_)

    def set_connected(self, connected: bool) -> None:
        self.available = connected
        for callback_ in list(self._subscribers):
            callback_()


@pytest.fixture
def bridge(hass: HomeAssistant) -> FakeBridge:
    return register_bridge(hass)


@pytest.fixture
def fast_pairing(monkeypatch):
    """A search for bulbs that is over in a moment."""
    monkeypatch.setattr(pairing, "DURATION", 0.3)
    monkeypatch.setattr(pairing, "INTERVAL", 0.01)
    monkeypatch.setattr(pairing, "SETTLE", 0.05)
    monkeypatch.setattr(pairing, "GRACE", 0.05)


def light_subentry(
    light_id: int = 1, kind: str = KIND_RGB_CCT, title: str = "Lamp"
) -> ConfigSubentryData:
    return ConfigSubentryData(
        data={CONF_LIGHT_ID: light_id, CONF_KIND: kind},
        subentry_type=SUBENTRY_LIGHT,
        title=title,
        unique_id=str(light_id),
    )


def group_subentry(
    group_id: int = 1,
    members: list[int] | None = None,
    effects: list[dict] | None = None,
    kind: str = KIND_RGB_CCT,
    title: str = "Room",
) -> ConfigSubentryData:
    return ConfigSubentryData(
        data={
            CONF_GROUP_ID: group_id,
            CONF_KIND: kind,
            CONF_MEMBERS: members or [],
            CONF_EFFECTS: effects or [],
        },
        subentry_type=SUBENTRY_GROUP,
        title=title,
        unique_id=f"group_{group_id}",
    )


def mesh_entry(*subentries: ConfigSubentryData) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title=f"FastCon ({BRIDGE})",
        data={CONF_BRIDGE: BRIDGE, CONF_MESH_KEY: MESH_KEY},
        subentries_data=list(subentries),
    )


async def start_setup(hass: HomeAssistant, source: str) -> str:
    """Start adding a mesh and pick where its lights come from. Returns the flow id."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    assert result["type"] == "menu"
    assert result["step_id"] == "user"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": source}
    )
    assert result["step_id"] == source
    return result["flow_id"]


async def setup_mesh(
    hass: HomeAssistant, *subentries: ConfigSubentryData
) -> MockConfigEntry:
    entry = mesh_entry(*subentries)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def subentry_id(entry: MockConfigEntry, unique_id: str) -> str:
    """The id of the mesh's light or group with this unique id."""
    return next(
        key for key, value in entry.subentries.items() if value.unique_id == unique_id
    )
