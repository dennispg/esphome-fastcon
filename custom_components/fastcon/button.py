"""A button on each group that writes the group's number into its member bulbs."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigSubentry
from homeassistant.const import EntityCategory, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import FastconConfigEntry
from .const import (
    CONF_GROUP_ID,
    CONF_LIGHT_ID,
    CONF_MEMBERS,
    DOMAIN,
    SUBENTRY_GROUP,
    SUBENTRY_LIGHT,
)
from .light import subentry_device_info


def _unique_id(subentry: ConfigSubentry) -> str:
    return f"{subentry.subentry_id}_assign_members"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: FastconConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add a button for each numbered group that has members."""
    registry = er.async_get(hass)
    lights = {
        subentry.data[CONF_LIGHT_ID]
        for subentry in entry.subentries.values()
        if subentry.subentry_type == SUBENTRY_LIGHT
    }
    for subentry_id, subentry in entry.subentries.items():
        if subentry.subentry_type != SUBENTRY_GROUP:
            continue
        # Only the members that are still lights of this mesh are written to
        members = [
            member for member in subentry.data.get(CONF_MEMBERS, []) if member in lights
        ]
        # Group 0 reaches every bulb as it is, and without members there is
        # nothing to write
        if subentry.data[CONF_GROUP_ID] != 0 and members:
            async_add_entities(
                [AssignMembersButton(entry, subentry, members)],
                config_subentry_id=subentry_id,
            )
        elif entity_id := registry.async_get_entity_id(
            Platform.BUTTON, DOMAIN, _unique_id(subentry)
        ):
            # The group had a button before its members were taken out
            registry.async_remove(entity_id)


class AssignMembersButton(ButtonEntity):
    """Writes the group's number into each member bulb, which then keeps it."""

    _attr_has_entity_name = True
    _attr_translation_key = "assign_members"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self, entry: FastconConfigEntry, subentry: ConfigSubentry, members: list[int]
    ) -> None:
        self._bridge = entry.runtime_data
        self._group_id: int = subentry.data[CONF_GROUP_ID]
        self._members = members
        self._attr_unique_id = _unique_id(subentry)
        self._attr_device_info = subentry_device_info(subentry)

    @property
    def available(self) -> bool:
        return self._bridge.available

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._bridge.async_add_listener(self.async_write_ha_state))

    async def async_press(self) -> None:
        for light_id in self._members:
            await self._bridge.async_send_set_group(light_id, self._group_id)
