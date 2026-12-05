"""Fades, flashes, the actions, and how a mesh shows up in Home Assistant."""

from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir

from custom_components.fastcon import light as light_module
from custom_components.fastcon.const import CONF_BRIDGE, CONF_MESH_KEY, DOMAIN
from custom_components.fastcon.system_health import _async_info

from .conftest import (
    BRIDGE,
    FakeEsphomeDevice,
    group_subentry,
    light_subentry,
    register_bridge,
    setup_mesh,
    start_setup,
)

LAMP = "light.lamp"
SET_GROUP_KEY = 0x20000


async def call(hass: HomeAssistant, service: str, entity_id: str = LAMP, **data):
    await hass.services.async_call(
        "light", service, {"entity_id": entity_id, **data}, blocking=True
    )


@pytest.fixture
def fast_fades(monkeypatch):
    monkeypatch.setattr(light_module, "_FADE_INTERVAL", 0.01)
    monkeypatch.setattr(light_module, "_FLASH_SHORT_SECONDS", 0.01)


async def test_a_transition_fades_in_from_off(
    hass: HomeAssistant, bridge, fast_fades
) -> None:
    await setup_mesh(hass, light_subentry(1))
    await call(hass, "turn_on", rgb_color=(255, 0, 0), transition=0.03)

    # The entity shows where the fade is going
    state = hass.states.get(LAMP)
    assert state.state == "on"
    assert state.attributes["brightness"] == 255
    assert len(bridge.calls) == 1

    await hass.async_block_till_done(wait_background_tasks=True)
    # Three steps of red, from dim to full
    assert bridge.light_data() == ["ab00ff000000", "d500ff000000", "ff00ff000000"]


async def test_a_transition_fades_between_colors_and_out(
    hass: HomeAssistant, bridge, fast_fades
) -> None:
    await setup_mesh(hass, light_subentry(1))
    await call(hass, "turn_on", rgb_color=(255, 0, 0))
    await call(hass, "turn_on", rgb_color=(0, 0, 255), transition=0.02)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert bridge.light_data()[1:] == ["ff8080000000", "ffff00000000"]

    await call(hass, "turn_off", transition=0.02)
    assert hass.states.get(LAMP).state == "off"
    await hass.async_block_till_done(wait_background_tasks=True)
    # Dimmed, then switched off
    assert bridge.light_data()[3:] == ["c0ff00000000", "81ff00000000", "00"]

    # The bulb was left at its dimmest, so on sends its brightness again
    await call(hass, "turn_on")
    assert bridge.light_data()[-1] == "ffff00000000"


async def test_a_new_command_stops_a_fade(
    hass: HomeAssistant, bridge, monkeypatch
) -> None:
    monkeypatch.setattr(light_module, "_FADE_INTERVAL", 0.2)
    await setup_mesh(hass, light_subentry(1))
    await call(hass, "turn_on", rgb_color=(255, 0, 0), transition=1)
    await call(hass, "turn_off")
    await hass.async_block_till_done(wait_background_tasks=True)
    assert bridge.light_data() == ["9a00ff000000", "00"]
    assert hass.states.get(LAMP).state == "off"


async def test_a_flash_shows_and_goes_back(
    hass: HomeAssistant, bridge, fast_fades
) -> None:
    await setup_mesh(hass, light_subentry(1))
    await call(hass, "turn_on", rgb_color=(0, 255, 0), flash="short")
    await hass.async_block_till_done(wait_background_tasks=True)
    # It was off, and is again
    assert bridge.light_data() == ["ff0000ff0000", "00"]
    assert hass.states.get(LAMP).state == "off"

    await call(hass, "turn_on", rgb_color=(255, 0, 0))
    await call(hass, "turn_on", rgb_color=(0, 255, 0), flash="short")
    await hass.async_block_till_done(wait_background_tasks=True)
    # Back to the red it showed
    assert bridge.light_data()[2:] == ["ff00ff000000", "ff0000ff0000", "ff00ff000000"]
    assert hass.states.get(LAMP).attributes["rgb_color"] == (255, 0, 0)


async def test_white_on_a_bulb_with_warm_and_cold_white(
    hass: HomeAssistant, bridge
) -> None:
    await setup_mesh(hass, light_subentry(1))
    assert hass.states.get(LAMP).attributes["supported_color_modes"] == [
        "color_temp",
        "rgb",
        "white",
    ]
    await call(hass, "turn_on", white=255)
    assert bridge.light_data() == ["ff0000007f7f"]
    assert hass.states.get(LAMP).attributes["color_mode"] == "white"


async def test_actions_for_automations(hass: HomeAssistant, bridge) -> None:
    await setup_mesh(
        hass,
        light_subentry(1, title="One"),
        light_subentry(2, title="Two"),
        group_subentry(4, members=[1, 2], title="Room"),
        group_subentry(0, title="All"),
    )
    await hass.services.async_call(
        DOMAIN, "set_group", {"entity_id": "light.one", "group_id": 7}, blocking=True
    )
    await hass.services.async_call(
        DOMAIN, "assign_members", {"entity_id": "light.room"}, blocking=True
    )
    assert bridge.sent() == [
        (SET_GROUP_KEY + 1, "210107"),
        (SET_GROUP_KEY + 1, "210104"),
        (SET_GROUP_KEY + 2, "210204"),
    ]

    for service, entity_id, data in (
        ("set_group", "light.room", {"group_id": 7}),
        ("assign_members", "light.one", {}),
        ("assign_members", "light.all", {}),
    ):
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                DOMAIN, service, {"entity_id": entity_id, **data}, blocking=True
            )
    assert len(bridge.calls) == 3


async def test_lights_hang_under_the_bridges_device(
    hass: HomeAssistant, bridge
) -> None:
    esphome = FakeEsphomeDevice(hass)
    devices = dr.async_get(hass)
    bridge_device = devices.async_get_or_create(
        config_entry_id=esphome.entry.entry_id,
        connections={(dr.CONNECTION_NETWORK_MAC, "aa:bb:cc:dd:ee:ff")},
    )
    entry = await setup_mesh(hass, light_subentry(1), group_subentry(4, members=[1]))

    mine = dr.async_entries_for_config_entry(devices, entry.entry_id)
    assert {device.via_device_id for device in mine} == {bridge_device.id}
    assert sorted(device.model for device in mine) == [
        "Color bulb with warm and cold white",
        "Group",
    ]


async def test_two_meshes_on_one_bridge_get_different_titles(
    hass: HomeAssistant, bridge
) -> None:
    await setup_mesh(hass)
    flow_id = await start_setup(hass, "manual")
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_BRIDGE: BRIDGE, CONF_MESH_KEY: "aabbccdd"}
    )
    assert result["title"] == f"FastCon ({BRIDGE}) 2"


async def test_a_bridge_that_is_gone_is_filed_for_repair(hass: HomeAssistant) -> None:
    entry = await setup_mesh(hass, light_subentry(1))
    issues = ir.async_get(hass)
    issue_id = f"bridge_missing_{entry.entry_id}"
    assert issues.async_get_issue(DOMAIN, issue_id) is not None

    register_bridge(hass)
    await hass.async_block_till_done()
    assert issues.async_get_issue(DOMAIN, issue_id) is None


async def test_a_bridge_that_is_only_offline_is_not(
    hass: HomeAssistant, bridge
) -> None:
    device = FakeEsphomeDevice(hass)
    entry = await setup_mesh(hass, light_subentry(1))
    device.set_connected(False)
    await hass.async_block_till_done()
    assert hass.states.get(LAMP).state == "unavailable"
    assert (
        ir.async_get(hass).async_get_issue(DOMAIN, f"bridge_missing_{entry.entry_id}")
        is None
    )


async def test_system_information(hass: HomeAssistant, bridge) -> None:
    await setup_mesh(hass, light_subentry(1), group_subentry(4, members=[1]))
    assert await _async_info(hass) == {
        "meshes": 1,
        "bridges_available": 1,
        "lights_and_groups": 2,
    }


FADE = {"name": "Fade", "mode": "fade", "speed": 100, "steps": [2, 3, 1, 5, 4, 6]}


def effect_light(light_id: int = 1, title: str = "Lamp"):
    subentry = light_subentry(light_id, title=title)
    return type(subentry)(
        **{**subentry, "data": {**subentry["data"], "effects": [FADE]}}
    )


async def test_an_effect_on_a_single_bulb(hass: HomeAssistant, bridge) -> None:
    await setup_mesh(hass, effect_light())
    assert hass.states.get(LAMP).attributes["effect_list"] == ["off", "Fade"]

    await call(hass, "turn_on", rgb_color=(255, 0, 0))
    await call(hass, "turn_on", effect="Fade")
    assert bridge.sent()[1:] == [
        # on first, in a slot of its own
        (0x50000 + 1, "2201ff"),
        # what the app was captured sending for bulb 1, six steps, at full speed
        (1, "880101420301050406"),
    ]
    state = hass.states.get(LAMP)
    assert state.state == "on"
    assert state.attributes["effect"] == "Fade"

    # Off, and on again restarts it
    await call(hass, "turn_off")
    await call(hass, "turn_on")
    assert [inner for _, inner in bridge.sent()[3:]] == [
        "2201",
        "2201ff",
        "880101420301050406",
    ]

    # A color ends it, in full
    await call(hass, "turn_on", effect="off")
    assert bridge.sent()[-1] == (1, "7201ff00ff")
    assert hass.states.get(LAMP).attributes["effect"] == "off"


async def test_a_flash_effect_on_a_single_bulb_sets_the_mode_bit(
    hass: HomeAssistant, bridge
) -> None:
    subentry = light_subentry(1)
    flash = {"name": "Flash", "mode": "flash", "speed": 50, "steps": [2, 4, 5]}
    await setup_mesh(
        hass,
        type(subentry)(
            **{**subentry, "data": {**subentry["data"], "effects": [flash]}}
        ),
    )
    await call(hass, "turn_on", effect="Flash")
    # The fork's capture of a three color flash starts 58 01 .. c2 04 05
    inner = bridge.sent()[-1][1]
    assert inner[:4] == "5801" and inner[6:] == "c20405"


async def test_a_groups_color_ends_a_members_own_effect(
    hass: HomeAssistant, bridge
) -> None:
    await setup_mesh(hass, effect_light(title="One"), group_subentry(4, members=[1]))
    await call(hass, "turn_on", "light.one", effect="Fade")
    await call(hass, "turn_on", "light.room", rgb_color=(0, 0, 255))
    assert hass.states.get("light.one").attributes["effect"] == "off"


async def test_effects_are_set_up_on_the_lights_form(
    hass: HomeAssistant, bridge
) -> None:
    entry = await setup_mesh(hass)
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "light"), context={"source": "user"}
    )
    form = {"name": "Lamp", "light_id": 4, "kind": "rgb"}
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {**form, "effects": [{"name": "Bad", "steps": ["orange"]}]}
    )
    assert result["errors"] == {"effects": "invalid_effects"}

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {
            **form,
            "effects": [{"name": "Blink", "mode": "flash", "steps": ["red", False]}],
        },
    )
    await hass.async_block_till_done()
    (subentry,) = entry.subentries.values()
    assert subentry.data["effects"] == [
        {"name": "Blink", "mode": "flash", "speed": 50, "steps": [2, 0]}
    ]
    assert hass.states.get(LAMP).attributes["effect_list"] == ["off", "Blink"]
