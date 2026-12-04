"""What the light entities send, and what they show."""

from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import (
    mock_restore_cache_with_extra_data,
)

from custom_components.fastcon.const import (
    KIND_CCT,
    KIND_RGB,
    KIND_RGB_WHITE,
    KIND_WHITE,
)
from custom_components.fastcon.light import (
    NEUTRAL_KELVIN,
    brightness_byte,
    white_bytes,
)

from .conftest import SEND_RAW, light_subentry, register_bridge, setup_mesh

LAMP = "light.lamp"


async def turn_on(hass: HomeAssistant, **data) -> None:
    await hass.services.async_call(
        "light", "turn_on", {"entity_id": LAMP, **data}, blocking=True
    )


async def turn_off(hass: HomeAssistant) -> None:
    await hass.services.async_call(
        "light", "turn_off", {"entity_id": LAMP}, blocking=True
    )


async def test_commands_are_addressed_and_keyed_by_light_id(
    hass: HomeAssistant, bridge
) -> None:
    await setup_mesh(hass, light_subentry(7))
    await turn_on(hass, rgb_color=(255, 0, 0))

    ((key, command),) = bridge.commands()
    assert key == 7
    assert command.command_type == 5
    assert command.forward is True
    # single control, 6 bytes of light data, for bulb 7
    assert command.inner.hex() == "7207ff00ff00000000000000"


async def test_color_goes_out_as_blue_red_green(hass: HomeAssistant, bridge) -> None:
    await setup_mesh(hass, light_subentry(1))
    await turn_on(hass, rgb_color=(16, 32, 48), brightness=128)

    assert bridge.light_data() == ["c03010200000"]
    state = hass.states.get(LAMP)
    assert state.state == "on"
    assert state.attributes["color_mode"] == "rgb"
    assert state.attributes["rgb_color"] == (16, 32, 48)
    assert state.attributes["brightness"] == 128


async def test_plain_on_before_any_color_keeps_the_bulbs_own_color(
    hass: HomeAssistant, bridge
) -> None:
    await setup_mesh(hass, light_subentry(1))
    await turn_on(hass)
    # Only the on bit and full brightness: no color bytes that would overwrite the bulb's
    assert bridge.light_data() == ["ff"]


async def test_off_then_on_sends_short_commands(hass: HomeAssistant, bridge) -> None:
    await setup_mesh(hass, light_subentry(1))
    await turn_on(hass, rgb_color=(255, 255, 255), brightness=255)
    await turn_off(hass)
    await turn_on(hass)

    assert bridge.light_data() == ["ffffffff0000", "00", "ff"]
    assert hass.states.get(LAMP).state == "on"


async def test_dimming_sends_the_color_too(hass: HomeAssistant, bridge) -> None:
    """Some bulbs ignore the brightness of the short command (#22)."""
    await setup_mesh(hass, light_subentry(1))
    await turn_on(hass, rgb_color=(255, 0, 0), brightness=255)
    await turn_on(hass, brightness=51)

    assert bridge.light_data() == ["ff00ff000000", "9900ff000000"]


async def test_picking_the_same_color_again_resends_it(
    hass: HomeAssistant, bridge
) -> None:
    await setup_mesh(hass, light_subentry(1))
    await turn_on(hass, rgb_color=(0, 255, 0))
    await turn_on(hass, rgb_color=(0, 255, 0))

    assert bridge.light_data() == ["ff0000ff0000", "ff0000ff0000"]


async def test_color_temperature(hass: HomeAssistant, bridge) -> None:
    await setup_mesh(hass, light_subentry(1, KIND_CCT))
    await turn_on(hass, color_temp_kelvin=2000)
    await turn_on(hass, color_temp_kelvin=6535)

    # warmest: warm white only. coldest: cold white only
    assert bridge.light_data() == ["ff000000ff00", "ff00000000ff"]
    assert hass.states.get(LAMP).attributes["color_mode"] == "color_temp"


def test_white_mix_is_balanced_in_the_middle() -> None:
    # Halfway in mireds between the two ends
    middle = round(1_000_000 / ((1_000_000 / 2000 + 1_000_000 / 6535) / 2))
    warm, cold = white_bytes(middle)
    assert abs(warm - cold) <= 2
    assert max(warm, cold) == 255
    # Out of range clamps to the ends
    assert white_bytes(1000) == (255, 0)
    assert white_bytes(10000) == (0, 255)


def test_brightness_byte() -> None:
    assert brightness_byte(255) == 127
    assert brightness_byte(128) == 64
    # On is never brightness 0
    assert brightness_byte(1) == 1


async def test_white_on_a_bulb_with_a_single_white(hass: HomeAssistant, bridge) -> None:
    await setup_mesh(hass, light_subentry(1, KIND_RGB_WHITE))
    await turn_on(hass, white=200)

    # The app's white payload (7f 7f) at the requested brightness
    assert bridge.light_data() == ["e40000007f7f"]
    state = hass.states.get(LAMP)
    assert state.attributes["color_mode"] == "white"
    assert state.attributes["brightness"] == 200


async def test_single_white_bulb(hass: HomeAssistant, bridge) -> None:
    await setup_mesh(hass, light_subentry(1, KIND_WHITE))
    await turn_on(hass, brightness=255)

    assert bridge.light_data() == ["ff0000007f7f"]
    assert hass.states.get(LAMP).attributes["color_mode"] == "brightness"


async def test_color_modes_by_bulb_type(hass: HomeAssistant, bridge) -> None:
    await setup_mesh(hass, light_subentry(1, KIND_RGB))
    assert hass.states.get(LAMP).attributes["supported_color_modes"] == ["rgb"]


async def test_lights_follow_the_bridge_coming_and_going(hass: HomeAssistant) -> None:
    await setup_mesh(hass, light_subentry(1))
    assert hass.states.get(LAMP).state == "unavailable"

    register_bridge(hass)
    await hass.async_block_till_done()
    assert hass.states.get(LAMP).state == "off"

    hass.services.async_remove("esphome", SEND_RAW)
    await hass.async_block_till_done()
    assert hass.states.get(LAMP).state == "unavailable"


async def test_a_failed_send_leaves_the_state_alone(hass: HomeAssistant) -> None:
    async def fail(call) -> None:
        raise HomeAssistantError("device is offline")

    hass.services.async_register("esphome", SEND_RAW, fail)
    await setup_mesh(hass, light_subentry(1))

    with pytest.raises(HomeAssistantError):
        await turn_on(hass, rgb_color=(255, 0, 0), brightness=10)

    state = hass.states.get(LAMP)
    assert state.state == "off"


async def test_state_survives_a_restart(hass: HomeAssistant, bridge) -> None:
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(LAMP, "off"),
                {
                    "brightness": 128,
                    "color_mode": "rgb",
                    "rgb_color": [0, 0, 255],
                    "color_temp_kelvin": None,
                },
            )
        ],
    )
    await setup_mesh(hass, light_subentry(1))
    assert hass.states.get(LAMP).state == "off"

    # The restored color is what the bulb is taken to show, so a plain on is short
    await turn_on(hass)
    assert bridge.light_data() == ["c0"]
    state = hass.states.get(LAMP)
    assert state.attributes["rgb_color"] == (0, 0, 255)
    assert state.attributes["brightness"] == 128


@pytest.mark.parametrize(
    ("kind", "light_data", "color_mode"),
    [
        # Warm and cold white in equal parts, where the bulb has both
        ("rgb_cct", "99000000ffff", "color_temp"),
        (KIND_CCT, "99000000ffff", "color_temp"),
        (KIND_RGB_WHITE, "990000007f7f", "white"),
        (KIND_RGB, "99ffffff0000", "rgb"),
        (KIND_WHITE, "990000007f7f", "brightness"),
    ],
)
async def test_dimming_before_any_color_sends_a_white(
    hass: HomeAssistant, bridge, kind: str, light_data: str, color_mode: str
) -> None:
    """The short command can't be relied on to dim, so a color has to go with it."""
    await setup_mesh(hass, light_subentry(1, kind))
    await turn_on(hass, brightness=51)

    assert bridge.light_data() == [light_data]
    state = hass.states.get(LAMP)
    assert state.attributes["brightness"] == 51
    assert state.attributes["color_mode"] == color_mode
    if color_mode == "color_temp":
        assert state.attributes["color_temp_kelvin"] == NEUTRAL_KELVIN


async def test_a_light_that_was_unavailable_at_shutdown_is_restored(
    hass: HomeAssistant, bridge
) -> None:
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(LAMP, "unavailable"),
                {
                    "is_on": True,
                    "brightness": 128,
                    "color_mode": "rgb",
                    "rgb_color": [0, 0, 255],
                    "color_temp_kelvin": None,
                },
            )
        ],
    )
    await setup_mesh(hass, light_subentry(1))
    state = hass.states.get(LAMP)
    assert state.state == "on"
    assert state.attributes["rgb_color"] == (0, 0, 255)
