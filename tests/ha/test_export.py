"""Reading a brMesh app export, and setting a mesh up from one."""

from __future__ import annotations

import base64
import json
from contextlib import contextmanager
from unittest.mock import patch

import pytest
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.fastcon.const import (
    CONF_BRIDGE,
    CONF_EFFECTS,
    CONF_GROUP_ID,
    CONF_KIND,
    CONF_LIGHT_ID,
    CONF_MEMBERS,
    CONF_MESH_KEY,
    KIND_CCT,
    KIND_RGB,
    KIND_RGB_CCT,
    KIND_WHITE,
    SUBENTRY_GROUP,
    SUBENTRY_LIGHT,
)
from custom_components.fastcon.export import ExportError, parse_export

from .conftest import BRIDGE, MESH_KEY, light_subentry, setup_mesh, start_setup

# The file selector hands the flow an upload's id
UPLOAD_ID = "0123456789abcdef0123456789abcdef"

BACKUP = {
    "Ctrlkey": MESH_KEY.upper(),
    "BleDv": [
        # Listed out of the app's order, which index gives
        {"addr": 2, "name": "Desk", "type": 43051, "groupId": 1, "index": 1},
        {"addr": 1, "name": "Sofa", "type": 43050, "groupId": 1, "index": 0},
        {"addr": 3, "name": "", "type": 43168, "groupId": 2, "index": 2},
        {"addr": 4, "name": "Plug", "type": 44181, "groupId": 0, "index": 3},
        {"addr": 300, "name": "Far", "type": 43050, "groupId": 0, "index": 4},
        {"addr": 5, "name": "Odd", "type": 1, "groupId": 0, "index": 5},
    ],
    "Group": [
        {"groupId": 1, "groupName": "Living room"},
        {"groupId": 2, "groupName": "Hall"},
        {"groupId": 3, "groupName": "Empty"},
    ],
    "Radar_Dv": [{"addr": 1, "name": "Porch", "type": 43050}],
    "R_Ctrlkey": "aabbccdd",
}


def encrypt(text: str) -> str:
    """Encrypt the way the app does."""
    padder = padding.PKCS7(128).padder()
    padded = padder.update(text.encode()) + padder.finalize()
    encryptor = Cipher(
        algorithms.AES(b"brgdbrgdbrgdbrgd"), modes.CBC(b"0392039203920300")
    ).encryptor()
    return base64.b64encode(encryptor.update(padded) + encryptor.finalize()).decode()


def test_backup_file() -> None:
    export = parse_export(encrypt(json.dumps(BACKUP)))

    assert export.mesh_key == MESH_KEY
    assert export.described.lights == [
        ("Sofa", {CONF_LIGHT_ID: 1, CONF_KIND: KIND_RGB_CCT}),
        ("Desk", {CONF_LIGHT_ID: 2, CONF_KIND: KIND_CCT}),
        ("Light 3", {CONF_LIGHT_ID: 3, CONF_KIND: KIND_RGB}),
        # A type that isn't known is offered everything
        ("Odd", {CONF_LIGHT_ID: 5, CONF_KIND: KIND_RGB_CCT}),
    ]
    assert export.described.groups == [
        (
            "Living room",
            {
                CONF_GROUP_ID: 1,
                # Its two bulbs differ
                CONF_KIND: KIND_RGB_CCT,
                CONF_MEMBERS: [1, 2],
                CONF_EFFECTS: [],
            },
        ),
        (
            "Hall",
            {
                CONF_GROUP_ID: 2,
                CONF_KIND: KIND_RGB,
                CONF_MEMBERS: [3],
                CONF_EFFECTS: [],
            },
        ),
    ]
    assert export.skipped == [
        "Plug: not a light",
        "Far: light ID 300 is above 255",
        "Empty: no lights in it",
        "1 radar lights: they are in a separate mesh with its own key",
    ]


def test_backup_already_decrypted_and_wrapped_in_whitespace() -> None:
    export = parse_export(f"\n  {json.dumps(BACKUP)}  \n")
    assert export.mesh_key == MESH_KEY
    assert len(export.described.lights) == 4


def test_base64_split_over_lines() -> None:
    text = encrypt(json.dumps(BACKUP))
    export = parse_export("\n".join(text[i : i + 60] for i in range(0, len(text), 60)))
    assert export.mesh_key == MESH_KEY


def test_share_code() -> None:
    devices = [
        {"a": 1, "n": "Sofa", "t": 0},
        {"a": 2, "n": "Desk", "t": 4},
        {"a": 2, "n": "Twin", "t": 0},
    ]
    export = parse_export(encrypt(f"{json.dumps(devices)};{MESH_KEY}"))

    assert export.mesh_key == MESH_KEY
    assert export.described.lights == [
        ("Sofa", {CONF_LIGHT_ID: 1, CONF_KIND: KIND_RGB_CCT}),
        ("Desk", {CONF_LIGHT_ID: 2, CONF_KIND: KIND_WHITE}),
    ]
    assert export.described.groups == []
    assert export.skipped == ["Twin: light ID 2 is used twice"]


def test_settings_file_holds_only_the_key() -> None:
    export = parse_export(
        "<?xml version='1.0' encoding='utf-8'?>\n<map>\n"
        '  <string name="ctrlKey">1A2B3C4D</string>\n</map>'
    )
    assert export.mesh_key == "1a2b3c4d"
    assert export.described.lights == []


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("", "empty"),
        ("not an export!", "not a brMesh export"),
        # Base64 of the right length that doesn't decrypt to anything
        (base64.b64encode(bytes(32)).decode(), "decrypted"),
        ("{}", "no mesh key and no lights"),
        ("<map></map>", "no mesh key"),
        (encrypt("neither JSON nor a list"), "not JSON"),
    ],
)
def test_what_is_not_an_export(text: str, reason: str) -> None:
    with pytest.raises(ExportError, match=reason):
        parse_export(text)


async def start_user_flow(hass: HomeAssistant) -> str:
    return await start_setup(hass, "app_export")


async def test_setup_from_an_export_adds_its_lights_and_groups(
    hass: HomeAssistant, bridge
) -> None:
    flow_id = await start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        flow_id,
        {CONF_BRIDGE: BRIDGE, "export_text": encrypt(json.dumps(BACKUP))},
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_BRIDGE: BRIDGE, CONF_MESH_KEY: MESH_KEY}
    entry = result["result"]
    subentries = {
        subentry.unique_id: (subentry.subentry_type, subentry.title)
        for subentry in entry.subentries.values()
    }
    assert subentries == {
        "1": (SUBENTRY_LIGHT, "Sofa"),
        "2": (SUBENTRY_LIGHT, "Desk"),
        "3": (SUBENTRY_LIGHT, "Light 3"),
        "5": (SUBENTRY_LIGHT, "Odd"),
        "group_1": (SUBENTRY_GROUP, "Living room"),
        "group_2": (SUBENTRY_GROUP, "Hall"),
    }
    assert hass.states.get("light.sofa") is not None
    assert hass.states.get("light.living_room") is not None


async def test_setup_from_an_uploaded_export(
    hass: HomeAssistant, bridge, tmp_path
) -> None:
    path = tmp_path / "BRMESH_BACKUP"
    path.write_text(encrypt(json.dumps(BACKUP)))

    @contextmanager
    def uploaded(hass, file_id):
        assert file_id == UPLOAD_ID
        yield path

    flow_id = await start_user_flow(hass)
    with patch("custom_components.fastcon.config_flow.process_uploaded_file", uploaded):
        result = await hass.config_entries.flow.async_configure(
            flow_id, {CONF_BRIDGE: BRIDGE, "export_file": UPLOAD_ID}
        )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_MESH_KEY] == MESH_KEY
    assert len(result["result"].subentries) == 6


async def test_setup_from_the_app_needs_an_export(hass: HomeAssistant, bridge) -> None:
    flow_id = await start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_BRIDGE: BRIDGE}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "no_export"}


async def test_an_export_without_a_key_asks_for_it(hass: HomeAssistant, bridge) -> None:
    lights_only = json.dumps({"BleDv": [{"addr": 1, "name": "Sofa", "type": 43050}]})
    flow_id = await start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_BRIDGE: BRIDGE, "export_text": lights_only}
    )
    assert result["errors"] == {CONF_MESH_KEY: "export_without_key"}

    result = await hass.config_entries.flow.async_configure(
        flow_id,
        {CONF_BRIDGE: BRIDGE, "export_text": lights_only, CONF_MESH_KEY: MESH_KEY},
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_MESH_KEY] == MESH_KEY
    assert len(result["result"].subentries) == 1


async def test_pasted_yaml_is_not_an_export(hass: HomeAssistant, bridge) -> None:
    flow_id = await start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        flow_id,
        {CONF_BRIDGE: BRIDGE, "export_text": 'fastcon:\n  mesh_key: "12345678"\n'},
    )
    assert result["errors"] == {"base": "invalid_export"}


async def test_setup_says_why_an_export_cannot_be_used(
    hass: HomeAssistant, bridge
) -> None:
    flow_id = await start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_BRIDGE: BRIDGE, "export_text": "not an export!"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_export"}
    assert result["description_placeholders"] == {
        "export_error": "it is not a brMesh export"
    }


async def start_app_export(hass: HomeAssistant, entry) -> str:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "app_export"}
    )
    assert result["step_id"] == "app_export"
    return result["flow_id"]


async def test_adding_from_an_export_to_a_mesh(hass: HomeAssistant, bridge) -> None:
    entry = await setup_mesh(hass, light_subentry(1, title="Lamp"))
    flow_id = await start_app_export(hass, entry)

    result = await hass.config_entries.options.async_configure(
        flow_id, {"export_text": encrypt(json.dumps(BACKUP))}
    )
    assert result["step_id"] == "app_export_pick"
    assert "Plug: not a light" in result["description_placeholders"]["skipped"]
    # Light 1 is there already
    (field,) = result["data_schema"].schema
    assert field.default() == ["2", "3", "5", "group_1", "group_2"]

    result = await hass.config_entries.options.async_configure(
        flow_id, {"import": ["2", "group_1"]}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert sorted(subentry.unique_id for subentry in entry.subentries.values()) == [
        "1",
        "2",
        "group_1",
    ]


async def test_an_export_for_another_mesh_is_refused(
    hass: HomeAssistant, bridge
) -> None:
    entry = await setup_mesh(hass)
    flow_id = await start_app_export(hass, entry)
    result = await hass.config_entries.options.async_configure(
        flow_id,
        {"export_text": json.dumps({**BACKUP, "Ctrlkey": "aabbccdd"})},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "export_other_mesh"}


async def test_an_export_with_nothing_new(hass: HomeAssistant, bridge) -> None:
    entry = await setup_mesh(hass, light_subentry(1))
    flow_id = await start_app_export(hass, entry)
    result = await hass.config_entries.options.async_configure(
        flow_id,
        {"export_text": json.dumps({"Ctrlkey": MESH_KEY, "BleDv": [{"addr": 1}]})},
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "nothing_in_export"


async def test_the_form_needs_an_export(hass: HomeAssistant, bridge) -> None:
    entry = await setup_mesh(hass)
    flow_id = await start_app_export(hass, entry)
    result = await hass.config_entries.options.async_configure(flow_id, {})
    assert result["errors"] == {"base": "no_export"}
