"""Config flow for FastCon: a mesh is a config entry, each light a subentry."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    SubentryFlowResult,
)
from homeassistant.const import CONF_NAME
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    ObjectSelector,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
)

from .bridge import bridge_names
from .const import (
    CONF_BRIDGE,
    CONF_EFFECTS,
    CONF_GROUP_ID,
    CONF_KIND,
    CONF_LIGHT_ID,
    CONF_MEMBERS,
    CONF_MESH_KEY,
    DOMAIN,
    KIND_RGB_CCT,
    KINDS,
    SUBENTRY_GROUP,
    SUBENTRY_LIGHT,
)
from .effects import EXAMPLE_EFFECTS, describe_effects, normalize_effects
from .protocol import parse_mesh_key


def group_unique_id(group_id: int) -> str:
    """A group's unique id among a mesh's subentries (a light's is its light id)."""
    return f"group_{group_id}"


class FastconConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up a mesh: which ESPHome device sends for it, and its key."""

    VERSION = 1

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        return {SUBENTRY_LIGHT: LightSubentryFlow, SUBENTRY_GROUP: GroupSubentryFlow}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._async_step_mesh("user", user_input)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._async_step_mesh("reconfigure", user_input)

    async def _async_step_mesh(
        self, step_id: str, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry() if step_id == "reconfigure" else None

        bridges = bridge_names(self.hass)
        # A bridge that is offline right now can still be kept
        if entry is not None and entry.data[CONF_BRIDGE] not in bridges:
            bridges.append(entry.data[CONF_BRIDGE])
        if not bridges:
            return self.async_abort(reason="no_bridge")

        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                mesh_key = parse_mesh_key(user_input[CONF_MESH_KEY]).hex()
            except ValueError:
                errors[CONF_MESH_KEY] = "invalid_mesh_key"
            else:
                data = {CONF_BRIDGE: user_input[CONF_BRIDGE], CONF_MESH_KEY: mesh_key}
                if entry is not None:
                    # The entry's update listener reloads it
                    return self.async_update_and_abort(
                        entry, title=_title(data), data=data
                    )
                self._async_abort_entries_match({CONF_MESH_KEY: mesh_key})
                return self.async_create_entry(title=_title(data), data=data)

        schema = vol.Schema(
            {
                vol.Required(CONF_BRIDGE): SelectSelector(
                    SelectSelectorConfig(
                        options=bridges, mode=SelectSelectorMode.DROPDOWN
                    )
                ),
                vol.Required(CONF_MESH_KEY): TextSelector(),
            }
        )
        suggested = user_input or (dict(entry.data) if entry else None)
        if suggested is None and len(bridges) == 1:
            suggested = {CONF_BRIDGE: bridges[0]}
        return self.async_show_form(
            step_id=step_id,
            data_schema=self.add_suggested_values_to_schema(schema, suggested),
            errors=errors,
        )


def _title(data: dict[str, Any]) -> str:
    return f"FastCon ({data[CONF_BRIDGE]})"


class LightSubentryFlow(ConfigSubentryFlow):
    """Add or change one light."""

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        return await self._async_step_light("user", user_input)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        return await self._async_step_light("reconfigure", user_input)

    async def _async_step_light(
        self, step_id: str, user_input: dict[str, Any] | None
    ) -> SubentryFlowResult:
        entry = self._get_entry()
        subentry = (
            self._get_reconfigure_subentry() if step_id == "reconfigure" else None
        )

        errors: dict[str, str] = {}
        if user_input is not None:
            light_id = int(user_input[CONF_LIGHT_ID])
            taken = any(
                other.unique_id == str(light_id)
                for other in entry.subentries.values()
                if other is not subentry
            )
            if taken:
                errors[CONF_LIGHT_ID] = "light_id_taken"
            else:
                title = user_input[CONF_NAME].strip()
                data = {CONF_LIGHT_ID: light_id, CONF_KIND: user_input[CONF_KIND]}
                if subentry is not None:
                    # The entry's update listener reloads it
                    return self.async_update_and_abort(
                        entry,
                        subentry,
                        title=title,
                        data=data,
                        unique_id=str(light_id),
                    )
                return self.async_create_entry(
                    title=title, data=data, unique_id=str(light_id)
                )

        schema = vol.Schema(
            {
                vol.Required(CONF_NAME): TextSelector(),
                vol.Required(CONF_LIGHT_ID): NumberSelector(
                    NumberSelectorConfig(
                        min=1, max=255, step=1, mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Required(CONF_KIND, default=KIND_RGB_CCT): SelectSelector(
                    SelectSelectorConfig(
                        options=KINDS,
                        mode=SelectSelectorMode.DROPDOWN,
                        translation_key=CONF_KIND,
                    )
                ),
            }
        )
        suggested = user_input
        if suggested is None and subentry is not None:
            suggested = {CONF_NAME: subentry.title, **subentry.data}
        return self.async_show_form(
            step_id=step_id,
            data_schema=self.add_suggested_values_to_schema(schema, suggested),
            errors=errors,
        )


class GroupSubentryFlow(ConfigSubentryFlow):
    """Add or change one group."""

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        return await self._async_step_group("user", user_input)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        return await self._async_step_group("reconfigure", user_input)

    async def _async_step_group(
        self, step_id: str, user_input: dict[str, Any] | None
    ) -> SubentryFlowResult:
        entry = self._get_entry()
        subentry = (
            self._get_reconfigure_subentry() if step_id == "reconfigure" else None
        )

        errors: dict[str, str] = {}
        placeholders = {"effects_error": ""}
        if user_input is not None:
            group_id = int(user_input[CONF_GROUP_ID])
            unique_id = group_unique_id(group_id)
            effects: list[dict[str, Any]] = []
            try:
                effects = normalize_effects(user_input.get(CONF_EFFECTS))
            except ValueError as err:
                errors[CONF_EFFECTS] = "invalid_effects"
                placeholders["effects_error"] = str(err)
            if any(
                other.unique_id == unique_id
                for other in entry.subentries.values()
                if other is not subentry
            ):
                errors[CONF_GROUP_ID] = "group_id_taken"

            if not errors:
                title = user_input[CONF_NAME].strip()
                data = {
                    CONF_GROUP_ID: group_id,
                    CONF_KIND: user_input[CONF_KIND],
                    CONF_MEMBERS: sorted(
                        int(member) for member in user_input.get(CONF_MEMBERS, [])
                    ),
                    CONF_EFFECTS: effects,
                }
                if subentry is not None:
                    # The entry's update listener reloads it
                    return self.async_update_and_abort(
                        entry, subentry, title=title, data=data, unique_id=unique_id
                    )
                return self.async_create_entry(
                    title=title, data=data, unique_id=unique_id
                )

        lights = sorted(
            (
                (other.data[CONF_LIGHT_ID], other.title)
                for other in entry.subentries.values()
                if other.subentry_type == SUBENTRY_LIGHT
            ),
        )
        schema = vol.Schema(
            {
                vol.Required(CONF_NAME): TextSelector(),
                vol.Required(CONF_GROUP_ID): NumberSelector(
                    NumberSelectorConfig(
                        min=0, max=255, step=1, mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Required(CONF_KIND, default=KIND_RGB_CCT): SelectSelector(
                    SelectSelectorConfig(
                        options=KINDS,
                        mode=SelectSelectorMode.DROPDOWN,
                        translation_key=CONF_KIND,
                    )
                ),
                vol.Optional(CONF_MEMBERS): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(
                                value=str(light_id), label=f"{title} ({light_id})"
                            )
                            for light_id, title in lights
                        ],
                        multiple=True,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(CONF_EFFECTS): ObjectSelector(),
            }
        )
        suggested = user_input
        if suggested is None and subentry is not None:
            suggested = {
                CONF_NAME: subentry.title,
                **subentry.data,
                # Without members whose light has since been removed
                CONF_MEMBERS: [
                    str(member)
                    for member in subentry.data.get(CONF_MEMBERS, [])
                    if any(member == light_id for light_id, _ in lights)
                ],
                CONF_EFFECTS: describe_effects(subentry.data.get(CONF_EFFECTS, [])),
            }
        elif suggested is None:
            suggested = {CONF_EFFECTS: EXAMPLE_EFFECTS}
        return self.async_show_form(
            step_id=step_id,
            data_schema=self.add_suggested_values_to_schema(schema, suggested),
            errors=errors,
            description_placeholders=placeholders,
        )
