"""Config flow for FastCon: a mesh is a config entry, each light a subentry."""

from __future__ import annotations

import asyncio
from types import MappingProxyType
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentry,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.const import CONF_NAME
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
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

from . import pairing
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
from .pairing import FoundBulb
from .protocol import parse_mesh_key

# The import form's one field: which of the bridge's lights and groups to add
CONF_IMPORT = "import"
# The pairing result form's field: which of the bulbs found to add as lights
CONF_BULBS = "bulbs"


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

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return FastconOptionsFlow()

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


class FastconOptionsFlow(OptionsFlow):
    """The mesh's Configure button: things that add several lights at once."""

    def __init__(self) -> None:
        # What can be imported, by the key it has in the form
        self._importable: dict[str, tuple[str, str, str, dict[str, Any]]] = {}
        self._session: pairing.PairingSession | None = None
        self._pairing: asyncio.Task[list[FoundBulb]] | None = None
        self._found: list[FoundBulb] = []

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_show_menu(step_id="init", menu_options=["pair", "import"])

    async def async_step_pair(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Explain what is about to happen, then search for new bulbs."""
        entry = self.config_entry
        placeholders = {"bridge": entry.data[CONF_BRIDGE]}
        if not entry.runtime_data.can_listen:
            return self.async_abort(
                reason="listen_unsupported", description_placeholders=placeholders
            )
        if user_input is None:
            return self.async_show_form(
                step_id="pair",
                data_schema=vol.Schema({}),
                description_placeholders={
                    **placeholders,
                    "seconds": str(round(pairing.DURATION)),
                },
            )
        return await self.async_step_search()

    async def async_step_search(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self.config_entry
        if self._pairing is None:
            taken = {
                subentry.data[CONF_LIGHT_ID]
                for subentry in entry.subentries.values()
                if subentry.subentry_type == SUBENTRY_LIGHT
            }
            self._session = pairing.PairingSession(self.hass, entry.runtime_data, taken)
            self._pairing = self.hass.async_create_task(self._session.async_run())
        if not self._pairing.done():
            return self.async_show_progress(
                step_id="search",
                progress_action="search",
                progress_task=self._pairing,
                description_placeholders={"seconds": str(round(pairing.DURATION))},
            )
        try:
            self._found = self._pairing.result()
        except HomeAssistantError:
            return self.async_show_progress_done(next_step_id="search_failed")
        return self.async_show_progress_done(next_step_id="found")

    async def async_step_search_failed(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_abort(
            reason="search_failed",
            description_placeholders={"bridge": self.config_entry.data[CONF_BRIDGE]},
        )

    async def async_step_found(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add the bulbs that were found as lights."""
        entry = self.config_entry
        other_mesh = self._session.other_mesh_count if self._session else 0
        if not self._found:
            # Bulbs that answered but hold another mesh's key were not reset
            return self.async_abort(
                reason="only_other_meshes" if other_mesh else "no_bulbs_found",
                description_placeholders={"other_mesh": str(other_mesh)},
            )

        if user_input is not None:
            for bulb in self._found:
                if str(bulb.light_id) not in user_input.get(CONF_BULBS, []):
                    continue
                self.hass.config_entries.async_add_subentry(
                    entry,
                    ConfigSubentry(
                        data=MappingProxyType(
                            {CONF_LIGHT_ID: bulb.light_id, CONF_KIND: bulb.kind}
                        ),
                        subentry_type=SUBENTRY_LIGHT,
                        title=f"Light {bulb.light_id}",
                        unique_id=str(bulb.light_id),
                    ),
                )
            return self.async_create_entry(data=dict(entry.options))

        def label(bulb: FoundBulb) -> str:
            notes = [bulb.mac]
            if not bulb.kind_known:
                notes.append(f"unknown type {bulb.identity.device_type}")
            if not bulb.confirmed:
                notes.append("no answer")
            return f"Light {bulb.light_id} ({', '.join(notes)})"

        confirmed = [str(bulb.light_id) for bulb in self._found if bulb.confirmed]
        schema = vol.Schema(
            {
                vol.Optional(CONF_BULBS, default=confirmed): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(
                                value=str(bulb.light_id), label=label(bulb)
                            )
                            for bulb in self._found
                        ],
                        multiple=True,
                        mode=SelectSelectorMode.LIST,
                    )
                ),
            }
        )
        return self.async_show_form(
            step_id="found",
            data_schema=schema,
            description_placeholders={
                "found": str(len(self._found)),
                "confirmed": str(len(confirmed)),
                "other_mesh": str(other_mesh),
            },
        )

    async def async_step_import(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add the lights and groups the bridge's own YAML declares."""
        entry = self.config_entry
        if user_input is not None:
            for key in user_input.get(CONF_IMPORT, []):
                subentry_type, unique_id, title, data = self._importable[key]
                self.hass.config_entries.async_add_subentry(
                    entry,
                    ConfigSubentry(
                        data=MappingProxyType(data),
                        subentry_type=subentry_type,
                        title=title,
                        unique_id=unique_id,
                    ),
                )
            return self.async_create_entry(data=dict(entry.options))

        try:
            described = await entry.runtime_data.async_describe()
        except HomeAssistantError as err:
            return self.async_abort(
                reason=err.translation_key or "describe_timeout",
                description_placeholders=err.translation_placeholders,
            )

        taken = {subentry.unique_id for subentry in entry.subentries.values()}
        self._importable = {}
        options: list[SelectOptionDict] = []
        for title, data in described.lights:
            unique_id = str(data[CONF_LIGHT_ID])
            if unique_id not in taken:
                self._importable[unique_id] = (SUBENTRY_LIGHT, unique_id, title, data)
                options.append(
                    SelectOptionDict(
                        value=unique_id, label=f"{title} (light {unique_id})"
                    )
                )
        for title, data in described.groups:
            unique_id = group_unique_id(data[CONF_GROUP_ID])
            if unique_id not in taken:
                self._importable[unique_id] = (SUBENTRY_GROUP, unique_id, title, data)
                options.append(
                    SelectOptionDict(
                        value=unique_id,
                        label=f"{title} (group {data[CONF_GROUP_ID]})",
                    )
                )
        if not options:
            return self.async_abort(
                reason="nothing_to_import",
                description_placeholders={"bridge": entry.data[CONF_BRIDGE]},
            )

        schema = vol.Schema(
            {
                vol.Optional(
                    CONF_IMPORT, default=list(self._importable)
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=options, multiple=True, mode=SelectSelectorMode.LIST
                    )
                )
            }
        )
        return self.async_show_form(
            step_id="import",
            data_schema=schema,
            description_placeholders={"bridge": entry.data[CONF_BRIDGE]},
        )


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
