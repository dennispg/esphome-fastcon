"""FastCon (BRmesh) BLE lights, sent through an ESPHome radio bridge."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .bridge import FastconBridge
from .const import CONF_BRIDGE, CONF_MESH_KEY
from .protocol import parse_mesh_key

PLATFORMS = [Platform.BUTTON, Platform.LIGHT]

FastconConfigEntry = ConfigEntry[FastconBridge]


async def async_setup_entry(hass: HomeAssistant, entry: FastconConfigEntry) -> bool:
    """Set up one mesh."""
    bridge = FastconBridge(
        hass, entry.data[CONF_BRIDGE], parse_mesh_key(entry.data[CONF_MESH_KEY])
    )
    bridge.async_start()
    entry.async_on_unload(bridge.async_stop)
    entry.runtime_data = bridge

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # Lights and groups are subentries: adding, changing or removing one reloads the mesh
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: FastconConfigEntry) -> bool:
    """Unload one mesh."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _async_reload(hass: HomeAssistant, entry: FastconConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
