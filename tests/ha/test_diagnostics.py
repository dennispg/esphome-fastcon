"""The diagnostics download."""

from __future__ import annotations

import json

from homeassistant.core import HomeAssistant

from custom_components.fastcon.diagnostics import async_get_config_entry_diagnostics

from .conftest import BRIDGE, MESH_KEY, group_subentry, light_subentry, setup_mesh


async def test_diagnostics_hold_the_mesh_without_its_key(
    hass: HomeAssistant, bridge
) -> None:
    entry = await setup_mesh(
        hass, light_subentry(3, title="Desk"), group_subentry(2, members=[3])
    )
    await hass.services.async_call(
        "light", "turn_on", {"entity_id": "light.desk"}, blocking=True
    )

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    text = json.dumps(diagnostics, default=str)
    assert MESH_KEY not in text
    assert diagnostics["entry"]["data"] == {
        "bridge": BRIDGE,
        "mesh_key": "**REDACTED**",
    }
    assert {subentry["title"] for subentry in diagnostics["entry"]["subentries"]} == {
        "Desk",
        "Room",
    }
    assert diagnostics["bridge"] == {
        "name": BRIDGE,
        "available": True,
        "connected": None,
        "can_listen": False,
        "can_describe": False,
        "protocol": 1,
        "protocol_needed": 1,
        "waits_for_reports": True,
        "payloads_sent": 1,
        "waiting_for_report": 0,
    }
