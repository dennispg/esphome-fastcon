"""Waiting for the bridge to report that a payload has gone out."""

from __future__ import annotations

import asyncio

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.fastcon import bridge as bridge_module
from custom_components.fastcon.const import SENT_EVENT

from .conftest import light_subentry, setup_mesh

LAMP = "light.lamp"
# The ESPHome device's own name; its actions are named fastcon_bridge_...
DEVICE = "fastcon-bridge"


def report(hass: HomeAssistant, key: int, result: str = "sent", device: str = DEVICE):
    hass.bus.async_fire(
        SENT_EVENT, {"device": device, "key": str(key), "result": result}
    )


def start_turn_on(hass: HomeAssistant, **data):
    # Not one of Home Assistant's tracked tasks, which block_till_done would wait for
    return hass.loop.create_task(
        hass.services.async_call(
            "light", "turn_on", {"entity_id": LAMP, **data}, blocking=True
        )
    )


async def settle(hass: HomeAssistant) -> None:
    """Let everything run that can, without waiting for the pending send."""
    for _ in range(20):
        await asyncio.sleep(0)


async def start_reporting(hass: HomeAssistant) -> None:
    """A first report tells the integration that this bridge sends them."""
    report(hass, 99)
    await hass.async_block_till_done()


async def test_without_reports_the_state_shows_at_once(
    hass: HomeAssistant, bridge
) -> None:
    await setup_mesh(hass, light_subentry(1))
    await hass.services.async_call(
        "light", "turn_on", {"entity_id": LAMP}, blocking=True
    )
    assert hass.states.get(LAMP).state == "on"


async def test_state_waits_for_the_report(hass: HomeAssistant, bridge) -> None:
    await setup_mesh(hass, light_subentry(1))
    await start_reporting(hass)

    task = start_turn_on(hass)
    await settle(hass)
    assert len(bridge.calls) == 1
    assert not task.done()
    assert hass.states.get(LAMP).state != "on"

    report(hass, 1)
    await task
    assert hass.states.get(LAMP).state == "on"


async def test_another_devices_report_is_ignored(hass: HomeAssistant, bridge) -> None:
    await setup_mesh(hass, light_subentry(1))
    await start_reporting(hass)

    task = start_turn_on(hass)
    await settle(hass)
    report(hass, 1, device="some-other-bridge")
    report(hass, 2)
    await settle(hass)
    assert not task.done()

    report(hass, 1)
    await task


async def test_dropped_payload_is_an_error(hass: HomeAssistant, bridge) -> None:
    await setup_mesh(hass, light_subentry(1))
    await start_reporting(hass)

    task = start_turn_on(hass)
    await settle(hass)
    report(hass, 1, result="dropped")
    with pytest.raises(HomeAssistantError):
        await task
    assert hass.states.get(LAMP).state != "on"


async def test_missing_report_stops_the_waiting(
    hass: HomeAssistant, bridge, monkeypatch
) -> None:
    monkeypatch.setattr(bridge_module, "SENT_TIMEOUT", 0.01)
    await setup_mesh(hass, light_subentry(1))
    await start_reporting(hass)

    # No report arrives: the command counts as sent after the timeout
    await start_turn_on(hass)
    assert hass.states.get(LAMP).state == "on"

    # And later sends don't wait, as with firmware that reports nothing
    monkeypatch.setattr(bridge_module, "SENT_TIMEOUT", 60)
    await hass.services.async_call(
        "light", "turn_off", {"entity_id": LAMP}, blocking=True
    )
    assert hass.states.get(LAMP).state == "off"
