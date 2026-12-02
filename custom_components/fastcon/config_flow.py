"""Config flow for FastCon: a mesh is a config entry, each light a subentry."""

from __future__ import annotations

import asyncio
from types import MappingProxyType
from typing import Any

import voluptuous as vol
from homeassistant.components.file_upload import process_uploaded_file
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentry,
    ConfigSubentryData,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.selector import (
    FileSelector,
    FileSelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    ObjectSelector,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
)

from . import pairing
from .bridge import Described, FastconBridge, bridge_names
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
from .export import MAX_EXPORT_SIZE, AppExport, ExportError, parse_export
from .pairing import FoundBulb
from .protocol import parse_mesh_key

# The import form's one field: which of the bridge's lights and groups to add
CONF_IMPORT = "import"
# The pairing result form's field: which of the bulbs found to add as lights
CONF_BULBS = "bulbs"
# A brMesh app export, as an uploaded file or as pasted text
CONF_EXPORT_FILE = "export_file"
CONF_EXPORT_TEXT = "export_text"

_EXPORT_FIELDS = {
    vol.Optional(CONF_EXPORT_TEXT): TextSelector(TextSelectorConfig(multiline=True)),
    vol.Optional(CONF_EXPORT_FILE): FileSelector(FileSelectorConfig(accept="*/*")),
}


def group_unique_id(group_id: int) -> str:
    """A group's unique id among a mesh's subentries (a light's is its light id)."""
    return f"group_{group_id}"


async def _async_read_export(
    hass: HomeAssistant, user_input: dict[str, Any]
) -> AppExport | None:
    """Read the export a form was given, if any. Raises ExportError if it can't be."""
    text = (user_input.get(CONF_EXPORT_TEXT) or "").strip()
    if file_id := user_input.get(CONF_EXPORT_FILE):

        def read() -> str:
            try:
                with process_uploaded_file(hass, file_id) as path:
                    if path.stat().st_size > MAX_EXPORT_SIZE:
                        raise ExportError("it is too large")
                    return path.read_text(encoding="utf-8", errors="replace")
            except (OSError, ValueError) as err:
                if isinstance(err, ExportError):
                    raise
                raise ExportError("the upload could not be read") from err

        text = await hass.async_add_executor_job(read)
    return parse_export(text) if text else None


def _without_upload(user_input: dict[str, Any] | None) -> dict[str, Any] | None:
    """A form's values to show again. An upload is gone once it has been read."""
    if user_input is None:
        return None
    return {key: value for key, value in user_input.items() if key != CONF_EXPORT_FILE}


def _skipped_text(export: AppExport) -> str:
    if not export.skipped:
        return ""
    return "\n\nLeft out: " + "; ".join(export.skipped) + "."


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
        """Ask where the mesh's lights should come from."""
        if not bridge_names(self.hass):
            return self.async_abort(reason="no_bridge")
        return self.async_show_menu(
            step_id="user", menu_options=["app_export", "from_bridge", "manual"]
        )

    async def async_step_app_export(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """The key, lights and groups from a brMesh app export."""
        return await self._async_step_mesh("app_export", user_input)

    async def async_step_from_bridge(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """The lights and groups from the bridge's own YAML; the key is typed in."""
        return await self._async_step_mesh("from_bridge", user_input)

    async def async_step_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Only the key. Lights are added by hand afterwards."""
        return await self._async_step_mesh("manual", user_input)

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
        placeholders = {"export_error": ""}
        if user_input is not None:
            described: Described | None = None
            given = (user_input.get(CONF_MESH_KEY) or "").strip()
            if step_id == "app_export":
                try:
                    export = await _async_read_export(self.hass, user_input)
                except ExportError as err:
                    errors["base"] = "invalid_export"
                    placeholders["export_error"] = str(err)
                else:
                    if export is None:
                        errors["base"] = "no_export"
                    else:
                        described = export.described
                        # The export's key is the one its lights obey
                        given = export.mesh_key or given
                        if not given:
                            errors[CONF_MESH_KEY] = "export_without_key"

            elif step_id == "from_bridge":
                try:
                    # Describing needs no key, and the bridge reports its own
                    described = await FastconBridge(
                        self.hass, user_input[CONF_BRIDGE], bytes(4)
                    ).async_describe()
                except HomeAssistantError as err:
                    errors["base"] = err.translation_key or "describe_timeout"
                else:
                    # The bridge's key is the one its lights obey
                    given = described.mesh_key or given
                    if not described.lights and not described.groups:
                        errors["base"] = "bridge_declares_nothing"
                    elif not given:
                        errors[CONF_MESH_KEY] = "bridge_without_key"

            mesh_key = None
            if not errors:
                try:
                    mesh_key = parse_mesh_key(given).hex()
                except ValueError:
                    errors[CONF_MESH_KEY] = "invalid_mesh_key"

            if mesh_key is not None and not errors:
                data = {CONF_BRIDGE: user_input[CONF_BRIDGE], CONF_MESH_KEY: mesh_key}
                if entry is not None:
                    # The entry's update listener reloads it
                    return self.async_update_and_abort(
                        entry, title=_title(data), data=data
                    )
                self._async_abort_entries_match({CONF_MESH_KEY: mesh_key})
                return self.async_create_entry(
                    title=_title(data),
                    data=data,
                    subentries=_subentries(described) if described else None,
                )

        fields: dict[Any, Any] = {
            vol.Required(CONF_BRIDGE): SelectSelector(
                SelectSelectorConfig(options=bridges, mode=SelectSelectorMode.DROPDOWN)
            ),
        }
        if step_id == "app_export":
            fields.update(_EXPORT_FIELDS)
            # Only for an export that holds no key
            fields[vol.Optional(CONF_MESH_KEY)] = TextSelector()
        elif step_id == "from_bridge":
            # Only for a bridge whose firmware doesn't report its key
            fields[vol.Optional(CONF_MESH_KEY)] = TextSelector()
        else:
            fields[vol.Required(CONF_MESH_KEY)] = TextSelector()
        suggested = _without_upload(user_input) or (dict(entry.data) if entry else None)
        if suggested is None and len(bridges) == 1:
            suggested = {CONF_BRIDGE: bridges[0]}
        return self.async_show_form(
            step_id=step_id,
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(fields), suggested
            ),
            errors=errors,
            description_placeholders=placeholders,
        )


def _title(data: dict[str, Any]) -> str:
    return f"FastCon ({data[CONF_BRIDGE]})"


def _described_subentries(
    described: Described,
) -> list[tuple[str, str, str, dict[str, Any]]]:
    """Lights and groups as (subentry type, unique id, title, data)."""
    return [
        (SUBENTRY_LIGHT, str(data[CONF_LIGHT_ID]), title, data)
        for title, data in described.lights
    ] + [
        (SUBENTRY_GROUP, group_unique_id(data[CONF_GROUP_ID]), title, data)
        for title, data in described.groups
    ]


def _subentries(described: Described) -> list[ConfigSubentryData]:
    """The subentries a new mesh starts with."""
    return [
        ConfigSubentryData(
            data=data, subentry_type=subentry_type, title=title, unique_id=unique_id
        )
        for subentry_type, unique_id, title, data in _described_subentries(described)
    ]


class FastconOptionsFlow(OptionsFlow):
    """The mesh's Configure button: things that add several lights at once."""

    def __init__(self) -> None:
        # What can be imported, by the key it has in the form
        self._importable: dict[str, tuple[str, str, str, dict[str, Any]]] = {}
        # What an app export held that can't be added, as text for the form
        self._skipped = ""
        self._session: pairing.PairingSession | None = None
        self._pairing: asyncio.Task[list[FoundBulb]] | None = None
        self._found: list[FoundBulb] = []

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_show_menu(
            step_id="init", menu_options=["pair", "import", "app_export"]
        )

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
            return self._add_picked(user_input)

        try:
            described = await entry.runtime_data.async_describe()
        except HomeAssistantError as err:
            return self.async_abort(
                reason=err.translation_key or "describe_timeout",
                description_placeholders=err.translation_placeholders,
            )

        placeholders = {"bridge": entry.data[CONF_BRIDGE]}
        if not self._offer(described):
            return self.async_abort(
                reason="nothing_to_import", description_placeholders=placeholders
            )
        return self._pick_form("import", placeholders)

    async def async_step_app_export(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add the lights and groups in a brMesh app export."""
        entry = self.config_entry
        errors: dict[str, str] = {}
        placeholders = {"export_error": ""}
        if user_input is not None:
            export = None
            try:
                export = await _async_read_export(self.hass, user_input)
            except ExportError as err:
                errors["base"] = "invalid_export"
                placeholders["export_error"] = str(err)
            if export is None and not errors:
                errors["base"] = "no_export"
            elif export is not None and export.mesh_key not in (
                None,
                entry.data[CONF_MESH_KEY],
            ):
                # Its bulbs obey another key, so they couldn't be controlled here
                errors["base"] = "export_other_mesh"
            elif export is not None:
                if not self._offer(export.described):
                    return self.async_abort(reason="nothing_in_export")
                self._skipped = _skipped_text(export)
                return await self.async_step_app_export_pick()

        return self.async_show_form(
            step_id="app_export",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(_EXPORT_FIELDS), _without_upload(user_input)
            ),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_app_export_pick(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self._add_picked(user_input)
        return self._pick_form("app_export_pick", {"skipped": self._skipped})

    def _offer(self, described: Described) -> bool:
        """Note which of these lights and groups the mesh doesn't have yet."""
        taken = {
            subentry.unique_id for subentry in self.config_entry.subentries.values()
        }
        self._importable = {
            unique_id: (subentry_type, unique_id, title, data)
            for subentry_type, unique_id, title, data in _described_subentries(
                described
            )
            if unique_id not in taken
        }
        return bool(self._importable)

    def _pick_form(
        self, step_id: str, placeholders: dict[str, str]
    ) -> ConfigFlowResult:
        """Ask which of the lights and groups on offer to add."""
        options = [
            SelectOptionDict(
                value=unique_id,
                label=f"{title} (light {data[CONF_LIGHT_ID]})"
                if subentry_type == SUBENTRY_LIGHT
                else f"{title} (group {data[CONF_GROUP_ID]})",
            )
            for subentry_type, unique_id, title, data in self._importable.values()
        ]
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
            step_id=step_id,
            data_schema=schema,
            description_placeholders=placeholders,
        )

    def _add_picked(self, user_input: dict[str, Any]) -> ConfigFlowResult:
        entry = self.config_entry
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
