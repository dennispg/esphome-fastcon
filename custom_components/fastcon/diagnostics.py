"""The diagnostics download of a mesh: its settings, lights and groups."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from . import FastconConfigEntry
from .const import CONF_MESH_KEY

# Whoever has the key can control the bulbs
_REDACT = {CONF_MESH_KEY}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: FastconConfigEntry
) -> dict[str, Any]:
    bridge = getattr(entry, "runtime_data", None)
    return {
        "entry": async_redact_data(entry.as_dict(), _REDACT),
        "bridge": bridge.diagnostics() if bridge is not None else None,
    }
