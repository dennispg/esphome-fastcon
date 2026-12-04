"""Which light id a bulb is given, and replacing a light's bulb."""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.fastcon.const import (
    CONF_KIND,
    CONF_RESERVED_LIGHT_IDS,
    KIND_RGB,
    KIND_RGB_CCT,
)
from custom_components.fastcon.protocol import decode_command

from .conftest import group_subentry, light_subentry, setup_mesh, subentry_id
from .test_pairing import (
    APP_KEY,
    KEY,
    ONE,
    THEIRS,
    TWO,
    TYPE_RGB,
    TYPE_RGB_CCT,
    FakeBulbs,
    heartbeat_frame,
    run_pairing,
)

THREE = bytes.fromhex("0102030405a3")
SET_GROUP_KEY = 0x20000


async def test_ids_of_bulbs_home_assistant_does_not_know_are_not_given_out(
    hass: HomeAssistant,
    fast_pairing,
) -> None:
    """Bulbs paired in the app and never added here still hold their light ids."""
    bulbs = FakeBulbs(hass, {ONE: TYPE_RGB_CCT})
    bulbs.strangers = {TWO: 1, THREE: 2}
    entry = await setup_mesh(hass)

    result = await run_pairing(hass, entry)
    assert bulbs.given == {ONE: (3, KEY)}
    assert result["description_placeholders"]["confirmed"] == "1"


async def test_a_heartbeat_from_before_the_id_was_given_confirms_nothing(
    hass: HomeAssistant,
    fast_pairing,
) -> None:
    bulbs = FakeBulbs(hass, {ONE: TYPE_RGB_CCT})
    bulbs.silent.add(ONE)
    bulbs.strangers = {TWO: 1}
    entry = await setup_mesh(hass)

    result = await run_pairing(hass, entry)
    # Light 1 was heard, but it is the other bulb: the new one got 2 and never answered
    assert bulbs.given == {ONE: (2, KEY)}
    assert result["description_placeholders"]["confirmed"] == "0"


async def test_a_paired_bulb_that_is_not_added_keeps_its_id(
    hass: HomeAssistant,
    fast_pairing,
) -> None:
    bulbs = FakeBulbs(hass, {ONE: TYPE_RGB_CCT, TWO: TYPE_RGB})
    # Neither answers afterwards, so only the record says their ids are taken
    bulbs.silent = {ONE, TWO}
    entry = await setup_mesh(hass)

    result = await run_pairing(hass, entry)
    assert result["step_id"] == "found"
    # Kept aside as soon as the search is over: the form may be closed
    assert entry.options[CONF_RESERVED_LIGHT_IDS] == [1, 2]

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"bulbs": ["1"]}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # Light 1 is a light now. Light 2 is only a bulb that holds the id.
    assert entry.options[CONF_RESERVED_LIGHT_IDS] == [2]

    bulbs.types[THREE] = TYPE_RGB_CCT
    result = await run_pairing(hass, entry)
    assert bulbs.given[THREE] == (3, KEY)


async def test_another_bridges_reports_are_not_this_ones(
    hass: HomeAssistant,
    fast_pairing,
) -> None:
    bulbs = FakeBulbs(hass, {ONE: TYPE_RGB_CCT})
    bulbs.device = "some-other-bridge"
    entry = await setup_mesh(hass)
    result = await run_pairing(hass, entry)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_bulbs_found"
    assert bulbs.given == {}


async def run_replace(hass: HomeAssistant, entry, unique_id: str) -> dict:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "replace"}
    )
    if result["type"] is not FlowResultType.FORM:
        return result
    assert result["step_id"] == "replace"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"light": subentry_id(entry, unique_id)}
    )
    if result["type"] is FlowResultType.SHOW_PROGRESS:
        assert result["progress_action"] == "replace_search"
        await hass.async_block_till_done(wait_background_tasks=True)
        result = await hass.config_entries.options.async_configure(result["flow_id"])
    return result


async def test_replacing_a_bulb_gives_the_new_one_the_lights_id(
    hass: HomeAssistant,
    fast_pairing,
) -> None:
    bulbs = FakeBulbs(hass, {ONE: TYPE_RGB})
    entry = await setup_mesh(
        hass,
        light_subentry(1, title="Sofa"),
        light_subentry(5, KIND_RGB_CCT, title="Desk"),
        group_subentry(4, members=[5]),
    )
    entity_id = "light.desk"
    assert hass.states.get(entity_id) is not None

    result = await run_replace(hass, entry, "5")
    await hass.async_block_till_done(wait_background_tasks=True)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "replaced"
    assert result["description_placeholders"] == {
        "light": "Desk",
        "light_id": "5",
        "group_note": " It was put back in Room.",
    }
    assert bulbs.given == {ONE: (5, KEY)}

    # The light is the same one, with the type the new bulb reported
    light = entry.subentries[subentry_id(entry, "5")]
    assert light.title == "Desk"
    assert light.data[CONF_KIND] == KIND_RGB
    assert hass.states.get(entity_id).attributes["supported_color_modes"] == ["rgb"]
    # Its group was written into the new bulb
    set_group = [
        decode_command(KEY, payload).inner.rstrip(b"\x00").hex()
        for key, payload in bulbs.payloads
        if key == SET_GROUP_KEY + 5
    ]
    assert set_group == ["210504"]
    # No light id was kept aside for it
    assert CONF_RESERVED_LIGHT_IDS not in entry.options


async def test_replacing_needs_one_reset_bulb(
    hass: HomeAssistant,
    fast_pairing,
) -> None:
    bulbs = FakeBulbs(hass, {ONE: TYPE_RGB, TWO: TYPE_RGB})
    entry = await setup_mesh(hass, light_subentry(5, title="Desk"))

    result = await run_replace(hass, entry, "5")
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "replace_several_bulbs"
    assert result["description_placeholders"]["found"] == "2"
    # Neither was touched
    assert bulbs.given == {}


async def test_replacing_stops_if_the_old_bulb_still_answers(
    hass: HomeAssistant,
    fast_pairing,
) -> None:
    bulbs = FakeBulbs(hass, {ONE: TYPE_RGB})
    # The bulb that is light 5 now is still on
    bulbs.strangers = {THREE: 5}
    entry = await setup_mesh(hass, light_subentry(5, title="Desk"))

    result = await run_replace(hass, entry, "5")
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "replace_old_bulb_heard"
    assert bulbs.given == {}


async def test_replacing_with_no_reset_bulb_around(
    hass: HomeAssistant,
    fast_pairing,
) -> None:
    bulbs = FakeBulbs(hass, {})
    bulbs.foreign = {THEIRS: APP_KEY}
    entry = await setup_mesh(hass, light_subentry(5, title="Desk"))
    result = await run_replace(hass, entry, "5")
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "only_other_meshes"


async def test_replacing_needs_a_light(hass: HomeAssistant, fast_pairing) -> None:
    FakeBulbs(hass, {})
    entry = await setup_mesh(hass)
    result = await run_replace(hass, entry, "5")
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_lights"


async def test_a_bulb_that_answers_last_is_still_heard(
    hass: HomeAssistant,
    fast_pairing,
    monkeypatch,
) -> None:
    """Its answer comes after the search itself is over."""
    from custom_components.fastcon import pairing

    monkeypatch.setattr(pairing, "GRACE", 0.5)
    bulbs = FakeBulbs(hass, {ONE: TYPE_RGB})
    bulbs.silent.add(ONE)
    entry = await setup_mesh(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "pair"}
    )
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})

    async def answer_late() -> None:
        import asyncio

        await asyncio.sleep(0.4)
        bulbs.hear("AA:00:00:00:00:00", heartbeat_frame(KEY, 1))

    task = hass.loop.create_task(answer_late())
    await hass.async_block_till_done(wait_background_tasks=True)
    await task
    result = await hass.config_entries.options.async_configure(result["flow_id"])
    assert result["description_placeholders"]["confirmed"] == "1"
