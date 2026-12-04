"""Importing the lights and groups a bridge's own YAML declares."""

from __future__ import annotations

import pytest
import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError

from custom_components.fastcon import bridge as bridge_module
from custom_components.fastcon.bridge import parse_described
from custom_components.fastcon.const import (
    CONF_EFFECTS,
    CONF_GROUP_ID,
    CONF_KIND,
    CONF_LIGHT_ID,
    CONF_MEMBERS,
    KIND_CCT,
    KIND_RGB,
    KIND_RGB_CCT,
    KIND_RGB_WHITE,
    KIND_WHITE,
)

from .conftest import (
    BRIDGE,
    MESH_KEY,
    group_subentry,
    light_subentry,
    setup_mesh,
    start_setup,
    subentry_id,
)

# What the firmware reports for tests/test-bridge-lights.yaml
REPORT = [
    {"type": "light", "name": "Light 1", "light_id": "1", "rgb": "1", "white": "1", "color_temperature": "1"},
    {"type": "light", "name": "Light 2", "light_id": "2", "rgb": "1", "white": "1", "color_temperature": "0"},
    {"type": "light", "name": "light_3", "light_id": "3", "rgb": "0", "white": "1", "color_temperature": "1"},
    {"type": "group", "name": "Room", "group_id": "1", "members": "1,2", "rgb": "1", "white": "1", "color_temperature": "1"},
    {"type": "effect", "group_id": "1", "name": "Red Flash", "mode": "flash", "speed": "60", "steps": "0200"},
    {"type": "effect", "group_id": "1", "name": "Rainbow Fade", "mode": "fade", "speed": "50", "steps": "020604050103"},
    {"type": "group", "name": "All Lights", "group_id": "0", "members": "", "rgb": "1", "white": "1", "color_temperature": "1"},
    {"type": "done", "lights": "3", "groups": "2"},
]  # fmt: skip
NOTHING = {"type": "done", "lights": "0", "groups": "0"}


def register_describe(
    hass: HomeAssistant, report: list[dict] | None, *later: list[dict]
) -> list[ServiceCall]:
    """Register a fastcon_describe action that answers with report (None: never).

    Each further report answers one more request. Returns the requests made.
    """
    reports = [report, *later]
    calls: list[ServiceCall] = []

    async def describe(call: ServiceCall) -> None:
        calls.append(call)
        report = reports[min(len(calls), len(reports)) - 1]
        # Someone else's answer, which must be ignored
        hass.bus.async_fire(
            "esphome.fastcon_config",
            {"request": "0", "type": "light", "name": "Stray", "light_id": "99"},
        )
        for event in report or []:
            hass.bus.async_fire(
                "esphome.fastcon_config",
                {"device_id": "abc", "request": str(call.data["request"]), **event},
            )

    hass.services.async_register(
        "esphome",
        f"{BRIDGE}_fastcon_describe",
        describe,
        vol.Schema({vol.Required("request"): int}),
    )
    return calls


async def start_import(hass: HomeAssistant, entry) -> dict:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    return await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "import"}
    )


async def test_import_adds_what_the_bridge_declares(
    hass: HomeAssistant, bridge
) -> None:
    register_describe(hass, REPORT)
    # Light 2 is in Home Assistant already, and stays as it is
    entry = await setup_mesh(hass, light_subentry(2, KIND_RGB, title="Mine"))

    result = await start_import(hass, entry)
    assert result["type"] is FlowResultType.FORM
    options = result["data_schema"].schema["import"].config["options"]
    assert [option["value"] for option in options] == ["1", "3", "group_1", "group_0"]
    assert options[0]["label"] == "Light 1 (light 1)"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"import": ["1", "3", "group_1", "group_0"]}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY

    by_id = {subentry.unique_id: subentry for subentry in entry.subentries.values()}
    assert set(by_id) == {"1", "2", "3", "group_1", "group_0"}
    assert by_id["1"].title == "Light 1"
    assert by_id["1"].data == {CONF_LIGHT_ID: 1, CONF_KIND: KIND_RGB_CCT}
    assert by_id["2"].title == "Mine"
    assert by_id["3"].data == {CONF_LIGHT_ID: 3, CONF_KIND: KIND_CCT}
    assert by_id["group_1"].data == {
        CONF_GROUP_ID: 1,
        CONF_KIND: KIND_RGB_CCT,
        CONF_MEMBERS: [1, 2],
        CONF_EFFECTS: [
            {"name": "Red Flash", "mode": "flash", "speed": 60, "steps": [2, 0]},
            {
                "name": "Rainbow Fade",
                "mode": "fade",
                "speed": 50,
                "steps": [2, 6, 4, 5, 1, 3],
            },
        ],
    }

    assert hass.states.get("light.light_1") is not None
    assert hass.states.get("light.room").attributes["effect_list"] == [
        "off",
        "Red Flash",
        "Rainbow Fade",
    ]
    assert hass.states.get("light.all_lights") is not None


async def test_import_only_adds_what_is_picked(hass: HomeAssistant, bridge) -> None:
    register_describe(hass, REPORT)
    entry = await setup_mesh(hass)

    result = await start_import(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"import": ["3"]}
    )
    await hass.async_block_till_done()
    assert [subentry.unique_id for subentry in entry.subentries.values()] == ["3"]


async def test_import_with_nothing_new(hass: HomeAssistant, bridge) -> None:
    register_describe(hass, [REPORT[1], {**NOTHING, "lights": "1"}])
    entry = await setup_mesh(hass, light_subentry(2, KIND_RGB_WHITE, title="Light 2"))

    result = await start_import(hass, entry)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "nothing_to_import"


async def test_import_from_a_bridge_without_the_action(
    hass: HomeAssistant, bridge
) -> None:
    entry = await setup_mesh(hass)
    result = await start_import(hass, entry)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "describe_unsupported"


async def test_import_from_a_bridge_that_does_not_answer(
    hass: HomeAssistant, bridge, monkeypatch
) -> None:
    register_describe(hass, None)
    entry = await setup_mesh(hass)

    # Don't wait the full ten seconds
    original = entry.runtime_data.async_describe
    monkeypatch.setattr(
        entry.runtime_data, "async_describe", lambda: original(timeout=0.01)
    )
    result = await start_import(hass, entry)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "describe_timeout"


async def test_setup_from_the_bridge_adds_what_it_declares(
    hass: HomeAssistant, bridge
) -> None:
    register_describe(hass, REPORT)
    flow_id = await start_setup(hass, "from_bridge")
    result = await hass.config_entries.flow.async_configure(
        flow_id, {"bridge": BRIDGE, "mesh_key": MESH_KEY}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {"bridge": BRIDGE, "mesh_key": MESH_KEY}
    subentries = {
        subentry.unique_id: subentry
        for subentry in result["result"].subentries.values()
    }
    assert sorted(subentries) == ["1", "2", "3", "group_0", "group_1"]
    assert [effect["name"] for effect in subentries["group_1"].data[CONF_EFFECTS]] == [
        "Red Flash",
        "Rainbow Fade",
    ]
    assert hass.states.get("light.room") is not None


async def test_setup_from_the_bridge_takes_its_mesh_key(
    hass: HomeAssistant, bridge
) -> None:
    register_describe(hass, [*REPORT[:-1], {**REPORT[-1], "mesh_key": "AABBCCDD"}])
    flow_id = await start_setup(hass, "from_bridge")
    result = await hass.config_entries.flow.async_configure(flow_id, {"bridge": BRIDGE})
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {"bridge": BRIDGE, "mesh_key": "aabbccdd"}
    assert len(result["result"].subentries) == 5


async def test_setup_from_a_bridge_that_reports_no_key_asks_for_it(
    hass: HomeAssistant, bridge
) -> None:
    register_describe(hass, REPORT)
    flow_id = await start_setup(hass, "from_bridge")
    result = await hass.config_entries.flow.async_configure(flow_id, {"bridge": BRIDGE})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"mesh_key": "bridge_without_key"}


async def test_setup_from_a_bridge_that_cannot_report(
    hass: HomeAssistant, bridge
) -> None:
    flow_id = await start_setup(hass, "from_bridge")
    result = await hass.config_entries.flow.async_configure(
        flow_id, {"bridge": BRIDGE, "mesh_key": MESH_KEY}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "describe_unsupported"}


async def test_setup_from_a_bridge_without_lights(hass: HomeAssistant, bridge) -> None:
    register_describe(hass, [NOTHING])
    flow_id = await start_setup(hass, "from_bridge")
    result = await hass.config_entries.flow.async_configure(
        flow_id, {"bridge": BRIDGE, "mesh_key": MESH_KEY}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "bridge_declares_nothing"}


def test_bulb_types_from_the_supports_options() -> None:
    def kind(rgb: str, white: str, color_temperature: str) -> str:
        described = parse_described(
            [
                {
                    "type": "light",
                    "name": "L",
                    "light_id": "1",
                    "rgb": rgb,
                    "white": white,
                    "color_temperature": color_temperature,
                }
            ]
        )
        return described.lights[0][1][CONF_KIND]

    assert kind("1", "1", "1") == KIND_RGB_CCT
    assert kind("1", "1", "0") == KIND_RGB_WHITE
    assert kind("1", "0", "1") == KIND_RGB
    assert kind("1", "0", "0") == KIND_RGB
    assert kind("0", "1", "1") == KIND_CCT
    assert kind("0", "1", "0") == KIND_WHITE
    assert kind("0", "0", "0") == KIND_WHITE


def test_a_garbled_report_is_read_as_far_as_it_goes() -> None:
    described = parse_described(
        [
            {"type": "light", "name": "No id"},
            {"type": "light", "name": "", "light_id": "4"},
            {"type": "group", "name": "G", "group_id": "2", "members": "4,x"},
            {"type": "group", "name": "H", "group_id": "3", "members": "4"},
            {"type": "effect", "group_id": "3", "name": "Same", "mode": "fade", "speed": "50", "steps": "02"},
            {"type": "effect", "group_id": "3", "name": "Same", "mode": "fade", "speed": "50", "steps": "04"},
            {"type": "effect", "group_id": "3", "name": "Bad", "mode": "fade", "speed": "50", "steps": "zz"},
            {"type": "unknown"},
        ]
    )  # fmt: skip
    assert described.lights == [("Light 4", {CONF_LIGHT_ID: 4, CONF_KIND: KIND_WHITE})]
    assert [title for title, _ in described.groups] == ["H"]
    assert described.groups[0][1][CONF_EFFECTS] == [
        {"name": "Same", "mode": "fade", "speed": 50, "steps": [2]}
    ]


async def test_import_offers_to_change_what_differs(
    hass: HomeAssistant, bridge
) -> None:
    register_describe(hass, REPORT)
    entry = await setup_mesh(
        hass,
        # Another type than the bridge declares, and a name of its own
        light_subentry(2, KIND_RGB, title="Mine"),
        # The same as the bridge declares
        light_subentry(3, KIND_CCT, title="light_3"),
        # Other members and no effects
        group_subentry(1, members=[2], title="Room"),
    )

    result = await start_import(hass, entry)
    add, update = result["data_schema"].schema
    assert add.default() == ["1", "group_0"]
    # Nothing is changed unless it is picked
    assert update.default() == []
    options = result["data_schema"].schema[update].config["options"]
    assert options == [
        # "Light 2" is the bridge's name for it too, but only for want of a better
        {"value": "2", "label": "Mine (light 2): type color, with a single white"},
        {
            "value": "group_1",
            "label": "Room (group 1): members 1, 2, effects Red Flash, Rainbow Fade",
        },
    ]
    assert (
        "1 more are in Home Assistant already"
        in (result["description_placeholders"]["notes"])
    )

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"import": [], "update": ["group_1"]}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY

    by_id = {subentry.unique_id: subentry for subentry in entry.subentries.values()}
    assert set(by_id) == {"2", "3", "group_1"}
    # Not picked, so as it was
    assert by_id["2"].data[CONF_KIND] == KIND_RGB
    assert by_id["group_1"].data[CONF_MEMBERS] == [1, 2]
    assert [effect["name"] for effect in by_id["group_1"].data[CONF_EFFECTS]] == [
        "Red Flash",
        "Rainbow Fade",
    ]
    assert hass.states.get("light.room").attributes["effect_list"] == [
        "off",
        "Red Flash",
        "Rainbow Fade",
    ]


async def test_import_reloads_the_mesh_once(
    hass: HomeAssistant, bridge, monkeypatch
) -> None:
    register_describe(hass, REPORT)
    entry = await setup_mesh(hass)

    starts = []
    original = bridge_module.FastconBridge.async_start
    monkeypatch.setattr(
        bridge_module.FastconBridge,
        "async_start",
        lambda self: (starts.append(self), original(self))[1],
    )
    result = await start_import(hass, entry)
    await hass.config_entries.options.async_configure(
        result["flow_id"], {"import": ["1", "2", "3", "group_1", "group_0"]}
    )
    await hass.async_block_till_done()
    assert len(entry.subentries) == 5
    assert len(starts) == 1


async def test_import_from_a_bridge_with_another_key_is_refused(
    hass: HomeAssistant, bridge
) -> None:
    register_describe(hass, [*REPORT[:-1], {**REPORT[-1], "mesh_key": "aabbccdd"}])
    entry = await setup_mesh(hass)
    result = await start_import(hass, entry)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "bridge_other_mesh"

    # The mesh's own key is fine
    register_describe(hass, [*REPORT[:-1], {**REPORT[-1], "mesh_key": MESH_KEY}])
    result = await start_import(hass, entry)
    assert result["type"] is FlowResultType.FORM


def register_offline_describe(hass: HomeAssistant) -> None:
    async def describe(call: ServiceCall) -> None:
        # What the ESPHome integration raises for a device that isn't connected
        raise HomeAssistantError(
            translation_domain="esphome", translation_key="action_call_failed"
        )

    hass.services.async_register("esphome", f"{BRIDGE}_fastcon_describe", describe)


async def test_import_from_a_bridge_that_is_offline(
    hass: HomeAssistant, bridge
) -> None:
    register_offline_describe(hass)
    entry = await setup_mesh(hass)
    result = await start_import(hass, entry)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "bridge_unavailable"
    assert result["description_placeholders"] == {"bridge": BRIDGE}


async def test_setup_from_a_bridge_that_is_offline(hass: HomeAssistant, bridge) -> None:
    register_offline_describe(hass)
    flow_id = await start_setup(hass, "from_bridge")
    result = await hass.config_entries.flow.async_configure(flow_id, {"bridge": BRIDGE})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "bridge_unavailable"}


async def test_setup_from_a_bridge_with_a_light_id_used_twice(
    hass: HomeAssistant, bridge
) -> None:
    twin = {**REPORT[0], "name": "Twin"}
    register_describe(
        hass,
        [*REPORT[:-1], twin, {**REPORT[-1], "lights": "4", "mesh_key": MESH_KEY}],
    )
    flow_id = await start_setup(hass, "from_bridge")
    result = await hass.config_entries.flow.async_configure(flow_id, {"bridge": BRIDGE})
    # The one that is left out is named before the mesh is made
    assert result["step_id"] == "confirm"
    assert result["description_placeholders"] == {
        "lights": "3",
        "groups": "2",
        "skipped": "\n\nLeft out: Twin: light ID 1 is used twice.",
    }

    result = await hass.config_entries.flow.async_configure(flow_id, {})
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert sorted(
        subentry.unique_id for subentry in result["result"].subentries.values()
    ) == ["1", "2", "3", "group_0", "group_1"]


async def test_a_report_with_parts_missing_is_asked_for_again(
    hass: HomeAssistant, bridge
) -> None:
    calls = register_describe(hass, [REPORT[0], REPORT[-1]], REPORT)
    entry = await setup_mesh(hass)
    result = await start_import(hass, entry)
    assert result["type"] is FlowResultType.FORM
    assert len(calls) == 2
    assert len(result["data_schema"].schema["import"].config["options"]) == 5


async def test_a_report_that_keeps_arriving_in_part_is_refused(
    hass: HomeAssistant, bridge
) -> None:
    calls = register_describe(hass, [REPORT[0], REPORT[-1]])
    entry = await setup_mesh(hass)
    result = await start_import(hass, entry)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "describe_incomplete"
    assert len(calls) == 2


def test_one_bad_effect_leaves_the_others() -> None:
    described = parse_described(
        [
            {"type": "group", "name": "G", "group_id": "2", "members": "4"},
            {"type": "effect", "group_id": "2", "name": "Good", "mode": "fade", "speed": "50", "steps": "02"},
            # Home Assistant keeps the name Off for no effect
            {"type": "effect", "group_id": "2", "name": "Off", "mode": "fade", "speed": "50", "steps": "04"},
            {"type": "done", "lights": "0", "groups": "1"},
        ]
    )  # fmt: skip
    assert described.complete
    assert [effect["name"] for effect in described.groups[0][1][CONF_EFFECTS]] == [
        "Good"
    ]
    assert len(described.skipped) == 1
    assert described.skipped[0].startswith("an effect of G: ")


@pytest.mark.parametrize(
    "event",
    [
        {"type": "light", "light_id": None},
        {"type": "group", "group_id": "1", "members": 5},
        {"type": "done", "lights": None},
    ],
)
def test_reports_with_values_of_the_wrong_type_are_left_out(event: dict) -> None:
    described = parse_described([event])
    assert described.lights == []
    assert described.groups == []


async def test_changing_a_lights_id_keeps_it_in_its_group(
    hass: HomeAssistant, bridge
) -> None:
    entry = await setup_mesh(
        hass, light_subentry(1, title="One"), group_subentry(4, members=[1])
    )
    result = await entry.start_subentry_reconfigure_flow(hass, subentry_id(entry, "1"))
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"name": "One", CONF_LIGHT_ID: 7, CONF_KIND: KIND_RGB}
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert result["type"] is FlowResultType.ABORT
    group = entry.subentries[subentry_id(entry, "group_4")]
    assert group.data[CONF_MEMBERS] == [7]
