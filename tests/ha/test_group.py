"""Group lights, the bulbs' built-in effects, and writing groups into bulbs."""

from __future__ import annotations

import pytest
from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError

from custom_components.fastcon.const import (
    CONF_EFFECTS,
    CONF_GROUP_ID,
    CONF_KIND,
    CONF_MEMBERS,
    KIND_RGB,
    SUBENTRY_GROUP,
)
from custom_components.fastcon.effects import normalize_effects

from .conftest import group_subentry, light_subentry, setup_mesh, subentry_id

ROOM = "light.room"
GROUP_KEY = 0x10000
SET_GROUP_KEY = 0x20000
GROUP_ON_KEY = 0x30000

EFFECTS = [
    {"name": "Red Flash", "mode": "flash", "speed": 60, "steps": [0x02, 0x00]},
    {"name": "RGB Fade", "mode": "fade", "speed": 50, "steps": [0x02, 0x04, 0x01]},
]


async def call(hass: HomeAssistant, service: str, entity_id: str, **data) -> None:
    await hass.services.async_call(
        "light", service, {"entity_id": entity_id, **data}, blocking=True
    )


async def test_a_group_is_one_broadcast(hass: HomeAssistant, bridge) -> None:
    await setup_mesh(
        hass,
        light_subentry(1, title="One"),
        light_subentry(2, title="Two"),
        group_subentry(5, members=[1, 2]),
    )
    await call(hass, "turn_on", ROOM, rgb_color=(255, 0, 0), brightness=255)

    # group control for lights (2a a8), group 5, 6 bytes of light data
    assert bridge.sent() == [(GROUP_KEY + 5, "932aa805ff00ff")]
    (_, command) = bridge.commands()[0]
    assert command.forward is True


async def test_members_follow_the_group_without_being_sent_to(
    hass: HomeAssistant, bridge
) -> None:
    await setup_mesh(
        hass,
        light_subentry(1, title="One"),
        light_subentry(2, title="Two"),
        light_subentry(3, title="Three"),
        group_subentry(5, members=[1, 2]),
    )
    await call(hass, "turn_on", ROOM, rgb_color=(0, 0, 255), brightness=128)

    for member in ("light.one", "light.two"):
        state = hass.states.get(member)
        assert state.state == "on"
        assert state.attributes["rgb_color"] == (0, 0, 255)
        assert state.attributes["brightness"] == 128
    assert hass.states.get("light.three").state == "off"
    assert len(bridge.calls) == 1

    # The member knows what its bulb shows now: off and on again is a short command
    await call(hass, "turn_off", "light.one")
    await call(hass, "turn_on", "light.one")
    assert bridge.sent()[1:] == [(1, "2201"), (1, "2201c0")]

    await call(hass, "turn_off", ROOM)
    assert bridge.sent()[-1] == (GROUP_KEY + 5, "432aa805")
    assert hass.states.get("light.one").state == "off"
    assert hass.states.get("light.two").state == "off"


async def test_group_zero_reaches_every_light(hass: HomeAssistant, bridge) -> None:
    await setup_mesh(
        hass,
        light_subentry(1, title="One"),
        light_subentry(2, title="Two"),
        group_subentry(0, title="All"),
    )
    await call(hass, "turn_on", "light.all", rgb_color=(0, 255, 0))

    assert bridge.sent() == [(GROUP_KEY, "932aa800ff0000ff")]
    assert hass.states.get("light.one").state == "on"
    assert hass.states.get("light.two").state == "on"


async def test_a_plain_group_on_gives_members_its_brightness(
    hass: HomeAssistant, bridge
) -> None:
    await setup_mesh(hass, light_subentry(1, title="One"), group_subentry(5, [1]))
    await call(hass, "turn_on", "light.one", rgb_color=(255, 0, 0), brightness=51)
    await call(hass, "turn_on", ROOM)

    # No color picked on the group yet, so its on is short and the bulb keeps its red
    assert bridge.sent()[-1] == (GROUP_KEY + 5, "432aa805ff")
    state = hass.states.get("light.one")
    assert state.attributes["rgb_color"] == (255, 0, 0)
    assert state.attributes["brightness"] == 255


async def test_starting_an_effect(hass: HomeAssistant, bridge) -> None:
    await setup_mesh(
        hass, light_subentry(1, title="One"), group_subentry(2, [1], EFFECTS)
    )
    state = hass.states.get(ROOM)
    assert state.attributes["effect_list"] == ["off", "Red Flash", "RGB Fade"]

    await call(hass, "turn_on", ROOM, effect="RGB Fade")

    assert bridge.sent() == [
        # the group is turned on first, keeping its color
        (GROUP_ON_KEY + 2, "432aa802ff"),
        # 3 steps, group 2, 51 ticks, first step with the 0x40 bit
        (GROUP_KEY + 2, "5c0233420401"),
    ]
    state = hass.states.get(ROOM)
    assert state.state == "on"
    assert state.attributes["effect"] == "RGB Fade"
    # The bulbs came on with the effect
    assert hass.states.get("light.one").state == "on"


async def test_a_flash_effect_sets_the_mode_bit(hass: HomeAssistant, bridge) -> None:
    await setup_mesh(hass, group_subentry(2, effects=EFFECTS))
    await call(hass, "turn_on", ROOM, effect="Red Flash")

    # 2 steps, group 2, 200 - 2*59 = 82 ticks, first step red with 0x80 and 0x40.
    # The second step is "off" (00), which the padding hides here.
    assert bridge.sent()[-1] == (GROUP_KEY + 2, "4c0252c2")


async def test_a_color_ends_the_effect_with_a_full_command(
    hass: HomeAssistant, bridge
) -> None:
    await setup_mesh(hass, group_subentry(2, effects=EFFECTS))
    await call(hass, "turn_on", ROOM, rgb_color=(255, 0, 0))
    await call(hass, "turn_on", ROOM, effect="RGB Fade")
    await call(hass, "turn_on", ROOM, effect="off")

    # The same color as before the effect, but in full: a short on wouldn't end it
    assert bridge.sent()[-1] == (GROUP_KEY + 2, "932aa802ff00ff")
    assert hass.states.get(ROOM).attributes["effect"] == "off"


async def test_on_after_off_restarts_the_selected_effect(
    hass: HomeAssistant, bridge
) -> None:
    await setup_mesh(hass, group_subentry(2, effects=EFFECTS))
    await call(hass, "turn_on", ROOM, effect="RGB Fade")
    await call(hass, "turn_off", ROOM)
    await call(hass, "turn_on", ROOM)

    assert [inner for _, inner in bridge.sent()] == [
        "432aa802ff",
        "5c0233420401",
        "432aa802",
        "432aa802ff",
        "5c0233420401",
    ]
    assert hass.states.get(ROOM).attributes["effect"] == "RGB Fade"


async def test_an_unknown_effect_is_refused(hass: HomeAssistant, bridge) -> None:
    await setup_mesh(hass, group_subentry(2, effects=EFFECTS))
    with pytest.raises(ServiceValidationError):
        await call(hass, "turn_on", ROOM, effect="Nope")
    assert bridge.calls == []


async def test_assign_members_writes_the_group_into_each_bulb(
    hass: HomeAssistant, bridge
) -> None:
    await setup_mesh(
        hass,
        light_subentry(1, title="One"),
        light_subentry(9, title="Nine"),
        group_subentry(4, members=[1, 9]),
    )
    await hass.services.async_call(
        "button",
        "press",
        {"entity_id": "button.room_assign_members"},
        blocking=True,
    )

    assert bridge.sent() == [
        (SET_GROUP_KEY + 1, "210104"),
        (SET_GROUP_KEY + 9, "210904"),
    ]
    # Sent without the forward bit, as the app does
    assert all(command.forward is False for _, command in bridge.commands())


async def test_no_assign_button_when_there_is_nothing_to_write(
    hass: HomeAssistant, bridge
) -> None:
    await setup_mesh(
        hass,
        light_subentry(1, title="One"),
        group_subentry(0, members=[1], title="All"),
        group_subentry(3, title="Empty"),
    )
    assert hass.states.async_entity_ids("button") == []


async def test_adding_a_group(hass: HomeAssistant, bridge) -> None:
    entry = await setup_mesh(
        hass, light_subentry(1, title="One"), light_subentry(2, title="Two")
    )

    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_GROUP), context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM

    # A mistake in the effects is reported, and the form stays open
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {
            "name": "Room",
            CONF_GROUP_ID: 3,
            CONF_KIND: KIND_RGB,
            CONF_EFFECTS: [{"name": "Bad", "steps": ["orange"]}],
        },
    )
    assert result["errors"] == {CONF_EFFECTS: "invalid_effects"}
    assert "orange" in result["description_placeholders"]["effects_error"]

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {
            "name": "Room",
            CONF_GROUP_ID: 3,
            CONF_KIND: KIND_RGB,
            CONF_MEMBERS: ["2", "1"],
            CONF_EFFECTS: [{"name": "Blink", "mode": "flash", "steps": ["red", False]}],
        },
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY

    subentry = next(
        value
        for value in entry.subentries.values()
        if value.subentry_type == SUBENTRY_GROUP
    )
    assert subentry.unique_id == "group_3"
    assert subentry.data == {
        CONF_GROUP_ID: 3,
        CONF_KIND: KIND_RGB,
        CONF_MEMBERS: [1, 2],
        CONF_EFFECTS: [
            {"name": "Blink", "mode": "flash", "speed": 50, "steps": [2, 0]}
        ],
    }
    assert hass.states.get(ROOM).attributes["effect_list"] == ["off", "Blink"]
    assert hass.states.get("button.room_assign_members") is not None


async def test_a_group_and_a_light_can_share_a_number(
    hass: HomeAssistant, bridge
) -> None:
    entry = await setup_mesh(hass, light_subentry(3), group_subentry(4))

    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_GROUP), context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"name": "Other", CONF_GROUP_ID: 4, CONF_KIND: KIND_RGB}
    )
    assert result["errors"] == {CONF_GROUP_ID: "group_id_taken"}

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"name": "Other", CONF_GROUP_ID: 3, CONF_KIND: KIND_RGB}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


def test_effects_are_checked() -> None:
    assert normalize_effects(None) == []
    assert normalize_effects([{"name": " A ", "steps": ["Warm White", 0x1F]}]) == [
        {"name": "A", "mode": "fade", "speed": 50, "steps": [0x08, 0x1F]}
    ]
    for bad in (
        "not a list",
        [{"steps": ["red"]}],
        [{"name": "A", "steps": []}],
        [{"name": "A", "steps": ["red"] * 10}],
        [{"name": "A", "steps": [0x20]}],
        [{"name": "A", "steps": ["red"], "mode": "strobe"}],
        [{"name": "A", "steps": ["red"], "speed": 0}],
        [{"name": "A", "steps": ["red"]}, {"name": "A", "steps": ["blue"]}],
        [{"name": "off", "steps": ["red"]}],
    ):
        with pytest.raises(ValueError):
            normalize_effects(bad)


async def test_ending_an_effect_before_any_color_sends_a_white(
    hass: HomeAssistant, bridge
) -> None:
    """A short "on" would leave the bulbs running the effect."""
    await setup_mesh(
        hass, light_subentry(1, title="One"), group_subentry(2, [1], EFFECTS)
    )
    await call(hass, "turn_on", ROOM, effect="RGB Fade")
    await call(hass, "turn_on", ROOM, effect="off")

    # Warm and cold white at full, for bulbs that have both
    assert bridge.sent()[-1] == (GROUP_KEY + 2, "932aa802ff000000ffff")
    state = hass.states.get(ROOM)
    assert state.attributes["effect"] == "off"
    assert state.attributes["color_mode"] == "color_temp"
    assert hass.states.get("light.one").attributes["color_mode"] == "color_temp"


async def test_a_member_sends_its_color_in_full_after_an_effect(
    hass: HomeAssistant, bridge
) -> None:
    await setup_mesh(
        hass, light_subentry(1, title="One"), group_subentry(2, [1], EFFECTS)
    )
    await call(hass, "turn_on", "light.one", rgb_color=(255, 0, 0))
    await call(hass, "turn_on", ROOM, effect="RGB Fade")
    # Its bulb no longer shows the red it remembers
    await call(hass, "turn_on", "light.one")
    assert bridge.sent()[-1] == (1, "7201ff00ff")


async def test_a_bulb_taken_out_of_a_group_is_told(hass: HomeAssistant, bridge) -> None:
    entry = await setup_mesh(
        hass,
        light_subentry(1, title="One"),
        light_subentry(2, title="Two"),
        group_subentry(4, members=[1, 2]),
    )
    group = subentry_id(entry, "group_4")

    result = await entry.start_subentry_reconfigure_flow(hass, group)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {"name": "Room", CONF_GROUP_ID: 4, CONF_KIND: KIND_RGB, CONF_MEMBERS: ["1"]},
    )
    assert result["type"] is FlowResultType.ABORT
    await hass.async_block_till_done(wait_background_tasks=True)
    # Group 0 in bulb 2: it obeys no numbered group any more
    assert bridge.sent() == [(SET_GROUP_KEY + 2, "2102")]

    # Removing the group clears it from the bulb that was left
    hass.config_entries.async_remove_subentry(entry, group)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert bridge.sent()[1:] == [(SET_GROUP_KEY + 1, "2101")]


async def test_a_bulb_moved_to_another_group_gets_that_groups_number(
    hass: HomeAssistant, bridge
) -> None:
    entry = await setup_mesh(
        hass,
        light_subentry(1, title="One"),
        group_subentry(4, members=[1], title="Room"),
        group_subentry(6, title="Other"),
    )
    hass.config_entries.async_update_subentry(
        entry,
        entry.subentries[subentry_id(entry, "group_4")],
        data={CONF_GROUP_ID: 4, CONF_KIND: KIND_RGB, CONF_MEMBERS: []},
    )
    hass.config_entries.async_update_subentry(
        entry,
        entry.subentries[subentry_id(entry, "group_6")],
        data={CONF_GROUP_ID: 6, CONF_KIND: KIND_RGB, CONF_MEMBERS: [1]},
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert bridge.sent() == [(SET_GROUP_KEY + 1, "210106")]


async def test_the_button_goes_when_the_members_do(hass: HomeAssistant, bridge) -> None:
    entry = await setup_mesh(
        hass, light_subentry(1, title="One"), group_subentry(4, members=[1])
    )
    assert hass.states.get("button.room_assign_members") is not None

    hass.config_entries.async_update_subentry(
        entry,
        entry.subentries[subentry_id(entry, "group_4")],
        data={CONF_GROUP_ID: 4, CONF_KIND: KIND_RGB, CONF_MEMBERS: []},
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get("button.room_assign_members") is None


async def test_the_button_only_writes_to_bulbs_that_are_lights(
    hass: HomeAssistant, bridge
) -> None:
    # Light 9 was removed after it was made a member
    await setup_mesh(
        hass, light_subentry(1, title="One"), group_subentry(4, members=[1, 9])
    )
    await hass.services.async_call(
        "button", "press", {"entity_id": "button.room_assign_members"}, blocking=True
    )
    assert bridge.sent() == [(SET_GROUP_KEY + 1, "210104")]


async def test_a_bulb_cannot_join_two_numbered_groups(
    hass: HomeAssistant, bridge
) -> None:
    entry = await setup_mesh(
        hass, light_subentry(1, title="One"), group_subentry(4, members=[1])
    )
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_GROUP), context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {"name": "Other", CONF_GROUP_ID: 5, CONF_KIND: KIND_RGB, CONF_MEMBERS: ["1"]},
    )
    assert result["errors"] == {CONF_MEMBERS: "member_in_other_group"}
    assert result["description_placeholders"]["members_error"] == "1 (in Room)"

    # Group 0 isn't written into bulbs, so it may overlap
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {"name": "Other", CONF_GROUP_ID: 0, CONF_KIND: KIND_RGB, CONF_MEMBERS: ["1"]},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
