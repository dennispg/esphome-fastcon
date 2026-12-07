"""Waiting for the bridge to report that a payload has gone out."""

from __future__ import annotations

import asyncio

import pytest
import voluptuous as vol
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir

from custom_components.fastcon import bridge as bridge_module

from .conftest import (
    SEND_RAW,
    FakeEsphomeDevice,
    fire_sent,
    group_subentry,
    light_subentry,
    setup_mesh,
)

LAMP = "light.lamp"


def outdated_issue(hass: HomeAssistant, entry):
    return ir.async_get(hass).async_get_issue(
        "fastcon", f"bridge_outdated_{entry.entry_id}"
    )


ROOM = "light.room"
GROUP_KEY = 0x10000
GROUP_ON_KEY = 0x30000
EFFECTS = [{"name": "Fade", "mode": "fade", "speed": 50, "steps": [2, 4]}]


def start_call(hass: HomeAssistant, service: str, entity_id: str = LAMP, **data):
    # Not one of Home Assistant's tracked tasks, which block_till_done would wait for
    return hass.loop.create_task(
        hass.services.async_call(
            "light", service, {"entity_id": entity_id, **data}, blocking=True
        )
    )


async def settle(hass: HomeAssistant) -> None:
    """Let everything run that can, without waiting for the pending send."""
    for _ in range(20):
        await asyncio.sleep(0)


def seq(bridge, index: int = -1) -> int:
    """The number the integration gave one of the payloads it sent."""
    return bridge.calls[index].data["seq"]


async def test_each_payload_gets_its_own_number(hass: HomeAssistant, bridge) -> None:
    await setup_mesh(hass, light_subentry(1))
    for _ in range(3):
        await hass.services.async_call(
            "light", "turn_on", {"entity_id": LAMP}, blocking=True
        )
    numbers = [call.data["seq"] for call in bridge.calls]
    assert len(set(numbers)) == 3
    assert numbers == sorted(numbers)


async def test_state_waits_for_the_report(hass: HomeAssistant, bridge) -> None:
    bridge.reports = None
    await setup_mesh(hass, light_subentry(1))

    task = start_call(hass, "turn_on")
    await settle(hass)
    assert len(bridge.calls) == 1
    assert not task.done()
    assert hass.states.get(LAMP).state != "on"

    fire_sent(hass, 1, seq(bridge))
    await task
    assert hass.states.get(LAMP).state == "on"


async def test_other_reports_are_ignored(hass: HomeAssistant, bridge) -> None:
    bridge.reports = None
    await setup_mesh(hass, light_subentry(1))

    task = start_call(hass, "turn_on")
    await settle(hass)
    # Another device's, another key's, and an earlier payload's under this key
    fire_sent(hass, 1, seq(bridge), name="some_other_bridge")
    fire_sent(hass, 2, seq(bridge))
    fire_sent(hass, 1, seq(bridge) - 1)
    await settle(hass)
    assert not task.done()

    fire_sent(hass, 1, seq(bridge))
    await task


async def test_dropped_payload_is_an_error(hass: HomeAssistant, bridge) -> None:
    bridge.reports = "dropped"
    await setup_mesh(hass, light_subentry(1))

    with pytest.raises(HomeAssistantError) as raised:
        await hass.services.async_call(
            "light",
            "turn_on",
            {"entity_id": LAMP, "rgb_color": (255, 0, 0), "brightness": 10},
            blocking=True,
        )
    assert raised.value.translation_key == "bridge_dropped"
    state = hass.states.get(LAMP)
    assert state.state == "off"
    # Nothing of the command that failed shows
    assert state.attributes.get("rgb_color") is None


async def test_a_report_settles_only_its_own_payload(
    hass: HomeAssistant, bridge
) -> None:
    """The first payload is on the air while the second waits in the queue."""
    bridge.reports = None
    await setup_mesh(hass, light_subentry(1))

    red = start_call(hass, "turn_on", rgb_color=(255, 0, 0))
    await settle(hass)
    blue = start_call(hass, "turn_on", rgb_color=(0, 0, 255))
    await settle(hass)
    assert len(bridge.calls) == 2

    fire_sent(hass, 1, seq(bridge, 0))
    await red
    assert not blue.done()
    assert hass.states.get(LAMP).attributes["rgb_color"] == (255, 0, 0)

    # The second one is dropped: the light keeps showing the first
    fire_sent(hass, 1, seq(bridge, 1), "dropped")
    with pytest.raises(HomeAssistantError):
        await blue
    assert hass.states.get(LAMP).attributes["rgb_color"] == (255, 0, 0)


async def test_a_replaced_payload_shares_its_replacements_result(
    hass: HomeAssistant, bridge
) -> None:
    """The second payload replaced the first in the queue: one report for both."""
    bridge.reports = None
    await setup_mesh(hass, light_subentry(1))

    red = start_call(hass, "turn_on", rgb_color=(255, 0, 0))
    await settle(hass)
    blue = start_call(hass, "turn_on", rgb_color=(0, 0, 255))
    await settle(hass)

    fire_sent(hass, 1, seq(bridge, 1))
    await red
    await blue
    assert hass.states.get(LAMP).attributes["rgb_color"] == (0, 0, 255)


async def test_missing_report_stops_the_waiting(
    hass: HomeAssistant, bridge, monkeypatch
) -> None:
    bridge.reports = None
    monkeypatch.setattr(bridge_module, "SENT_TIMEOUT", 0.01)
    await setup_mesh(hass, light_subentry(1))

    # No report arrives: the command counts as sent after the timeout
    await start_call(hass, "turn_on")
    assert hass.states.get(LAMP).state == "on"

    # Later sends don't wait
    monkeypatch.setattr(bridge_module, "SENT_TIMEOUT", 60)
    await hass.services.async_call(
        "light", "turn_off", {"entity_id": LAMP}, blocking=True
    )
    assert hass.states.get(LAMP).state == "off"

    # Until a report arrives again
    fire_sent(hass, 1, seq(bridge))
    await hass.async_block_till_done()
    task = start_call(hass, "turn_on")
    await settle(hass)
    assert not task.done()
    fire_sent(hass, 1, seq(bridge))
    await task


async def test_an_effect_waits_for_the_on_before_it(
    hass: HomeAssistant, bridge
) -> None:
    """Queued first, the effect could take the slot of an older group command."""
    bridge.reports = None
    await setup_mesh(hass, group_subentry(2, effects=EFFECTS))

    task = start_call(hass, "turn_on", ROOM, effect="Fade")
    await settle(hass)
    assert [call.data["key"] for call in bridge.calls] == [GROUP_ON_KEY + 2]

    fire_sent(hass, GROUP_ON_KEY + 2, seq(bridge))
    await settle(hass)
    assert [call.data["key"] for call in bridge.calls][1:] == [GROUP_KEY + 2]
    fire_sent(hass, GROUP_KEY + 2, seq(bridge))
    await task
    assert hass.states.get(ROOM).attributes["effect"] == "Fade"


async def test_without_reports_an_effect_gives_the_on_a_moment(
    hass: HomeAssistant, bridge, monkeypatch
) -> None:
    bridge.reports = None
    monkeypatch.setattr(bridge_module, "SENT_TIMEOUT", 0.01)
    monkeypatch.setattr(bridge_module, "SCENE_DELAY", 0.05)
    await setup_mesh(hass, group_subentry(2, effects=EFFECTS))

    task = start_call(hass, "turn_on", ROOM, effect="Fade")
    await asyncio.sleep(0.03)
    assert len(bridge.calls) == 1
    await task
    assert len(bridge.calls) == 2


async def test_an_offline_bridge_is_named_in_the_error(hass: HomeAssistant) -> None:
    async def fail(call) -> None:
        # What the ESPHome integration raises for a device that isn't connected
        raise HomeAssistantError(
            translation_domain="esphome", translation_key="action_call_failed"
        )

    hass.services.async_register("esphome", SEND_RAW, fail)
    await setup_mesh(hass, light_subentry(1))

    with pytest.raises(HomeAssistantError) as raised:
        await hass.services.async_call(
            "light", "turn_on", {"entity_id": LAMP}, blocking=True
        )
    assert raised.value.translation_domain == "fastcon"
    assert raised.value.translation_key == "bridge_unavailable"
    assert hass.states.get(LAMP).state == "off"


async def test_a_bridge_with_older_firmware_is_told_apart(hass: HomeAssistant) -> None:
    async def send_raw(call) -> None:
        pass

    # Before payloads were numbered, the action took two arguments
    hass.services.async_register(
        "esphome",
        SEND_RAW,
        send_raw,
        vol.Schema({vol.Required("key"): int, vol.Required("data"): str}),
    )
    entry = await setup_mesh(hass, light_subentry(1))

    with pytest.raises(HomeAssistantError) as raised:
        await hass.services.async_call(
            "light", "turn_on", {"entity_id": LAMP}, blocking=True
        )
    assert raised.value.translation_key == "bridge_outdated"
    # And it is filed as something to repair
    assert outdated_issue(hass, entry) is not None


async def test_lights_follow_the_device_connecting(hass: HomeAssistant, bridge) -> None:
    """Home Assistant keeps an ESPHome device's actions while it is offline."""
    device = FakeEsphomeDevice(hass)
    await setup_mesh(hass, light_subentry(1))
    assert hass.states.get(LAMP).state == "off"

    device.set_connected(False)
    await hass.async_block_till_done()
    assert hass.states.get(LAMP).state == "unavailable"

    device.set_connected(True)
    await hass.async_block_till_done()
    assert hass.states.get(LAMP).state == "off"


async def test_a_bridge_below_the_needed_version_is_filed_for_repair(
    hass: HomeAssistant, bridge, monkeypatch
) -> None:
    """The bridge says which version it has, and the integration which it needs."""
    monkeypatch.setattr(bridge_module, "MIN_BRIDGE_PROTOCOL", 3)
    entry = await setup_mesh(hass, light_subentry(1))
    assert outdated_issue(hass, entry) is None

    fire_sent(hass, 99, 1, protocol=2)
    await hass.async_block_till_done()
    issue = outdated_issue(hass, entry)
    assert issue is not None
    assert issue.translation_placeholders == {
        "bridge": "fastcon_bridge",
        "found": "2",
        "needed": "3",
    }

    # Flashed with a newer version than is needed, which is fine
    fire_sent(hass, 99, 2, protocol=4)
    await hass.async_block_till_done()
    assert outdated_issue(hass, entry) is None


async def test_a_bridge_that_says_no_version_is_older_than_any(
    hass: HomeAssistant, bridge
) -> None:
    entry = await setup_mesh(hass, light_subentry(1))
    fire_sent(hass, 99, 1, protocol=None)
    await hass.async_block_till_done()
    assert outdated_issue(hass, entry).translation_placeholders["found"] == "0"

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert outdated_issue(hass, entry) is None
