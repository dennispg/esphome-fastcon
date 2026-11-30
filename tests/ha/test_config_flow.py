"""Setting up a mesh and adding lights through the UI flows."""

from __future__ import annotations

from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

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

from .conftest import BRIDGE, MESH_KEY, light_subentry, register_bridge, setup_mesh


async def test_user_flow_creates_a_mesh(hass: HomeAssistant, bridge) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_BRIDGE: BRIDGE, CONF_MESH_KEY: "12 34 56 78"}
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
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_BRIDGE: BRIDGE, CONF_MESH_KEY: "nothex"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_MESH_KEY: "invalid_mesh_key"}


async def test_user_flow_rejects_a_mesh_already_set_up(
    hass: HomeAssistant, bridge
) -> None:
    await setup_mesh(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_BRIDGE: BRIDGE, CONF_MESH_KEY: MESH_KEY}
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
