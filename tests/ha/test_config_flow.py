"""Setting up a mesh and adding lights through the UI flows."""

from __future__ import annotations

import ast
import json
from pathlib import Path

from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.fastcon.const import (
    CONF_BRIDGE,
    CONF_KIND,
    CONF_LIGHT_ID,
    CONF_MESH_KEY,
    DOMAIN,
    KIND_RGB,
    KIND_RGB_WHITE,
    SUBENTRY_LIGHT,
)

from .conftest import (
    BRIDGE,
    MESH_KEY,
    FakeEsphomeDevice,
    light_subentry,
    mesh_entry,
    register_bridge,
    setup_mesh,
    start_setup,
)


async def test_user_flow_creates_a_mesh(hass: HomeAssistant, bridge) -> None:
    flow_id = await start_setup(hass, "manual")
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_BRIDGE: BRIDGE, CONF_MESH_KEY: "12 34 56 78"}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == f"FastCon ({BRIDGE})"
    assert result["data"] == {CONF_BRIDGE: BRIDGE, CONF_MESH_KEY: MESH_KEY}


async def test_user_flow_without_a_bridge_aborts(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_bridge"


async def test_user_flow_rejects_a_bad_key(hass: HomeAssistant, bridge) -> None:
    flow_id = await start_setup(hass, "manual")
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_BRIDGE: BRIDGE, CONF_MESH_KEY: "nothex"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_MESH_KEY: "invalid_mesh_key"}


async def test_user_flow_rejects_a_mesh_already_set_up(
    hass: HomeAssistant, bridge
) -> None:
    await setup_mesh(hass)
    flow_id = await start_setup(hass, "manual")
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_BRIDGE: BRIDGE, CONF_MESH_KEY: MESH_KEY}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_reconfigure_moves_the_mesh_to_another_bridge(
    hass: HomeAssistant, bridge
) -> None:
    entry = await setup_mesh(hass, light_subentry(1))
    other = register_bridge(hass, "other_bridge")

    result = await entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_BRIDGE: "other_bridge", CONF_MESH_KEY: MESH_KEY}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_BRIDGE] == "other_bridge"

    await hass.services.async_call(
        "light", "turn_on", {"entity_id": "light.lamp"}, blocking=True
    )
    assert len(other.calls) == 1
    assert bridge.calls == []


async def test_adding_a_light_creates_its_entity(hass: HomeAssistant, bridge) -> None:
    entry = await setup_mesh(hass)

    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_LIGHT), context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {"name": "Desk lamp", CONF_LIGHT_ID: 4, CONF_KIND: KIND_RGB_WHITE},
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY

    (subentry,) = entry.subentries.values()
    assert subentry.title == "Desk lamp"
    assert subentry.unique_id == "4"
    assert subentry.data == {CONF_LIGHT_ID: 4, CONF_KIND: KIND_RGB_WHITE}

    state = hass.states.get("light.desk_lamp")
    assert state is not None
    assert state.attributes["supported_color_modes"] == ["rgb", "white"]


async def test_adding_a_light_with_a_used_id_is_refused(
    hass: HomeAssistant, bridge
) -> None:
    entry = await setup_mesh(hass, light_subentry(4))

    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_LIGHT), context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {"name": "Second", CONF_LIGHT_ID: 4, CONF_KIND: KIND_RGB},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_LIGHT_ID: "light_id_taken"}
    assert len(entry.subentries) == 1


async def test_changing_a_light(hass: HomeAssistant, bridge) -> None:
    entry = await setup_mesh(hass, light_subentry(1), light_subentry(2, title="Two"))
    subentry_id = next(
        key for key, value in entry.subentries.items() if value.unique_id == "1"
    )

    result = await entry.start_subentry_reconfigure_flow(hass, subentry_id)
    assert result["type"] is FlowResultType.FORM

    # Another light's id is refused
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"name": "Lamp", CONF_LIGHT_ID: 2, CONF_KIND: KIND_RGB}
    )
    assert result["errors"] == {CONF_LIGHT_ID: "light_id_taken"}

    # Its own id is fine
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"name": "Lamp", CONF_LIGHT_ID: 1, CONF_KIND: KIND_RGB}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.subentries[subentry_id].data[CONF_KIND] == KIND_RGB
    assert hass.states.get("light.lamp").attributes["supported_color_modes"] == ["rgb"]


async def test_reconfigure_refuses_another_meshs_key(
    hass: HomeAssistant, bridge
) -> None:
    await setup_mesh(hass)
    other = MockConfigEntry(
        domain=DOMAIN,
        title="Upstairs",
        data={CONF_BRIDGE: BRIDGE, CONF_MESH_KEY: "aabbccdd"},
    )
    other.add_to_hass(hass)
    assert await hass.config_entries.async_setup(other.entry_id)

    result = await other.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_BRIDGE: BRIDGE, CONF_MESH_KEY: MESH_KEY}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_MESH_KEY: "mesh_key_in_use"}

    # Its own key, written another way, is no clash
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_BRIDGE: BRIDGE, CONF_MESH_KEY: "AA BB CC DD"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    # The name it was given stays
    assert other.title == "Upstairs"


async def test_reconfigure_renames_a_mesh_that_has_the_default_name(
    hass: HomeAssistant, bridge
) -> None:
    entry = await setup_mesh(hass)
    register_bridge(hass, "other_bridge")
    result = await entry.start_reconfigure_flow(hass)
    await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_BRIDGE: "other_bridge", CONF_MESH_KEY: MESH_KEY}
    )
    assert entry.title == "FastCon (other_bridge)"


async def test_an_offline_bridge_is_not_offered(hass: HomeAssistant, bridge) -> None:
    """Home Assistant keeps an ESPHome device's actions while it is offline."""
    device = FakeEsphomeDevice(hass)
    device.available = False
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_bridge"

    device.available = True
    await start_setup(hass, "manual")


async def test_configure_needs_the_mesh_to_be_loaded(
    hass: HomeAssistant, bridge
) -> None:
    entry = mesh_entry()
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_loaded"


def _strings(node: ast.AST) -> set[str]:
    """The string constants in an expression: both sides of an `a if x else b`."""
    return {
        child.value
        for child in ast.walk(node)
        if isinstance(child, ast.Constant) and isinstance(child.value, str)
    }


def test_every_error_and_abort_reason_has_a_text() -> None:
    """A key without one shows in the form as the key itself."""
    source = Path(__file__).parents[2] / "custom_components" / "fastcon"
    texts = json.loads((source / "translations" / "en.json").read_text())

    flow_keys: set[str] = set()
    describe_errors: set[str] = set()
    exception_keys: set[str] = set()
    for path in source.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Assign):
                target = node.targets[0]
                # errors[...] = "key", self._search_error = "key"
                if (
                    isinstance(target, ast.Subscript)
                    and isinstance(target.value, ast.Name)
                    and target.value.id == "errors"
                    and not isinstance(node.value, ast.Call)
                ) or (
                    isinstance(target, ast.Attribute) and target.attr == "_search_error"
                ):
                    flow_keys |= _strings(node.value)
                elif isinstance(target, ast.Name) and target.id == "_DESCRIBE_ERRORS":
                    describe_errors |= _strings(node.value)
            elif isinstance(node, ast.FunctionDef) and node.name == "_describe_error":
                for child in ast.walk(node):
                    if isinstance(child, ast.Return) and child.value is not None:
                        describe_errors |= _strings(child.value)
            elif isinstance(node, ast.keyword) and node.arg == "reason":
                if not isinstance(node.value, ast.Call):
                    flow_keys |= _strings(node.value)
            elif isinstance(node, ast.keyword) and node.arg == "translation_key":
                if node.value != ast.Constant("kind"):
                    exception_keys |= _strings(node.value) - {"kind"}
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "_error"
            ):
                exception_keys |= _strings(node.args[0])
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "_t"
            ):
                # Words the flows put into their forms
                exception_keys |= {f"text_{name}" for name in _strings(node.args[0])}

    sections = [texts["config"], texts["options"]]
    sections += texts["config_subentries"].values()
    known = set()
    for section in sections:
        known |= set(section.get("error", {})) | set(section.get("abort", {}))

    assert len(flow_keys) > 20
    assert flow_keys - known == set()
    assert len(describe_errors) == 5
    # Asking a bridge fails as a form error at setup, and as an abort afterwards
    assert describe_errors - set(texts["config"]["error"]) == set()
    assert describe_errors - set(texts["options"]["abort"]) == set()
    assert len(exception_keys) > 5
    # Repair issues are named the same way
    assert exception_keys - set(texts["exceptions"]) - set(texts["issues"]) == set()
    # The texts of flow steps the code no longer has would be dead weight too
    assert set(texts["exceptions"]) - exception_keys == set()
