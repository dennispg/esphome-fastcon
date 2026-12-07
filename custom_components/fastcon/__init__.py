"""FastCon (BRmesh) BLE lights, sent through an ESPHome radio bridge."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir

from .bridge import FastconBridge, missing_issue_id, outdated_issue_id
from .const import (
    CONF_BRIDGE,
    CONF_GROUP_ID,
    CONF_MEMBERS,
    CONF_MESH_KEY,
    DOMAIN,
    SUBENTRY_GROUP,
)
from .protocol import parse_mesh_key

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.BUTTON, Platform.LIGHT]

FastconConfigEntry = ConfigEntry[FastconBridge]


@dataclass
class _MeshState:
    """What is kept for a mesh from one setup of its entry to the next."""

    reload_pending: bool = False
    # The numbered group each light was a member of, by light id. None until the
    # mesh has been set up once.
    groups: dict[int, int] | None = None


def _state(hass: HomeAssistant, entry: ConfigEntry) -> _MeshState:
    return hass.data.setdefault(DOMAIN, {}).setdefault(entry.entry_id, _MeshState())


def _numbered_groups(entry: ConfigEntry) -> dict[int, int]:
    """The numbered group each light is a member of, by light id."""
    groups: dict[int, int] = {}
    for subentry in entry.subentries.values():
        if (
            subentry.subentry_type == SUBENTRY_GROUP
            and subentry.data[CONF_GROUP_ID] != 0
        ):
            for member in subentry.data.get(CONF_MEMBERS, []):
                groups.setdefault(member, subentry.data[CONF_GROUP_ID])
    return groups


async def async_setup_entry(hass: HomeAssistant, entry: FastconConfigEntry) -> bool:
    """Set up one mesh."""
    bridge = FastconBridge(
        hass,
        entry.data[CONF_BRIDGE],
        parse_mesh_key(entry.data[CONF_MESH_KEY]),
        entry.entry_id,
    )
    bridge.async_start()
    entry.async_on_unload(bridge.async_stop)
    entry.runtime_data = bridge

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # Lights and groups are subentries: adding, changing or removing one reloads the mesh
    entry.async_on_unload(entry.add_update_listener(_async_reload))

    # Each light and group shows as reached through the bridge's ESPHome device
    if (via := bridge.device_id) is not None:
        devices = dr.async_get(hass)
        for device in dr.async_entries_for_config_entry(devices, entry.entry_id):
            if device.via_device_id != via:
                devices.async_update_device(device.id, via_device_id=via)

    state = _state(hass, entry)
    before, state.groups = state.groups, _numbered_groups(entry)
    if before is not None:
        # A bulb keeps obeying a group until it is told otherwise
        left = {
            light_id: state.groups.get(light_id, 0)
            for light_id, group_id in before.items()
            if state.groups.get(light_id) != group_id
        }
        if left:
            entry.async_create_background_task(
                hass,
                _async_leave_groups(bridge, state, before, left),
                "fastcon leave groups",
            )
    return True


async def _async_leave_groups(
    bridge: FastconBridge,
    state: _MeshState,
    before: dict[int, int],
    left: dict[int, int],
) -> None:
    """Write their new group (0 for none) into bulbs that left a numbered group."""
    for light_id, group_id in left.items():
        try:
            await bridge.async_send_set_group(light_id, group_id)
        except HomeAssistantError as err:
            _LOGGER.warning(
                "Light %s was taken out of group %s but couldn't be told (%s). "
                "It keeps obeying that group until the mesh is reloaded with the "
                "bridge online.",
                light_id,
                before[light_id],
                err,
            )
            # As if it were still in the group, so the next setup tries again
            if state.groups is not None:
                state.groups[light_id] = before[light_id]
        else:
            _LOGGER.debug("Light %s now obeys group %s", light_id, group_id)


async def async_unload_entry(hass: HomeAssistant, entry: FastconConfigEntry) -> bool:
    """Unload one mesh."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: FastconConfigEntry) -> None:
    hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    ir.async_delete_issue(hass, DOMAIN, outdated_issue_id(entry.entry_id))
    ir.async_delete_issue(hass, DOMAIN, missing_issue_id(entry.entry_id))


async def _async_reload(hass: HomeAssistant, entry: FastconConfigEntry) -> None:
    """Reload the mesh once for the changes that were made together.

    An import adds its lights one after the other, and each calls this.
    """
    state = _state(hass, entry)
    if state.reload_pending:
        return
    state.reload_pending = True
    # Let the other calls for the same batch of changes see that this one is on it
    await asyncio.sleep(0)
    state.reload_pending = False
    await hass.config_entries.async_reload(entry.entry_id)
