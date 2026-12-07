"""Config flow for FastCon: a mesh is a config entry, each light a subentry."""

from __future__ import annotations

import asyncio
import logging
from types import MappingProxyType
from typing import Any

import voluptuous as vol
from homeassistant.components.file_upload import process_uploaded_file
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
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
from homeassistant.helpers import translation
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
    CONF_RESERVED_LIGHT_IDS,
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

_LOGGER = logging.getLogger(__name__)

# The import form's fields: which of the lights and groups on offer to add, and
# which of the ones Home Assistant has already to change to what was read
CONF_IMPORT = "import"
CONF_UPDATE = "update"
# The replace form's field: the light whose bulb is being replaced
CONF_LIGHT = "light"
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
    if not text:
        return None
    return await hass.async_add_executor_job(parse_export, text)


def _without_upload(user_input: dict[str, Any] | None) -> dict[str, Any] | None:
    """A form's values to show again. An upload is gone once it has been read."""
    if user_input is None:
        return None
    return {key: value for key, value in user_input.items() if key != CONF_EXPORT_FILE}


def _given_twice(user_input: dict[str, Any]) -> bool:
    """Whether a form was given an export both as text and as a file."""
    return bool(
        (user_input.get(CONF_EXPORT_TEXT) or "").strip()
        and user_input.get(CONF_EXPORT_FILE)
    )


class _Texts:
    """The words the forms are filled in with, in Home Assistant's language.

    They are kept with the integration's exception messages, as text_<name>, since
    translation files have no place for text that code puts into a form.
    """

    hass: HomeAssistant
    _texts: dict[str, str] | None = None

    async def _async_load_texts(self) -> None:
        if self._texts is None:
            language = self.hass.config.language
            self._texts = {
                **await translation.async_get_translations(
                    self.hass, language, "exceptions", [DOMAIN]
                ),
                **await translation.async_get_translations(
                    self.hass, language, "selector", [DOMAIN]
                ),
            }

    def _t(self, name: str, /, **placeholders: Any) -> str:
        text = (self._texts or {}).get(
            f"component.{DOMAIN}.exceptions.text_{name}.message", name
        )
        for key, value in placeholders.items():
            text = text.replace(f"{{{key}}}", str(value))
        return text

    def _kind_name(self, kind: str) -> str:
        return (self._texts or {}).get(
            f"component.{DOMAIN}.selector.kind.options.{kind}", kind
        )

    def _skipped_text(self, skipped: list[str]) -> str:
        if not skipped:
            return ""
        return "\n\n" + self._t("left_out", items="; ".join(skipped))

    def _changes(
        self,
        subentry: ConfigSubentry,
        title: str,
        data: dict[str, Any],
        has_effects: bool,
    ) -> tuple[str, dict[str, Any], list[str]]:
        """What reading a light or group again would change: (title, data, in words)."""
        changed: list[str] = []
        new_data = dict(subentry.data)
        # A name the source made up for want of one is no reason to rename anything
        made_up = (
            f"Light {data.get(CONF_LIGHT_ID)}",
            f"Group {data.get(CONF_GROUP_ID)}",
            "All",
        )
        if title != subentry.title and title not in made_up:
            changed.append(self._t("change_name", name=title))
        else:
            title = subentry.title
        if data[CONF_KIND] != subentry.data.get(CONF_KIND):
            new_data[CONF_KIND] = data[CONF_KIND]
            changed.append(
                self._t("change_type", type=self._kind_name(data[CONF_KIND]))
            )
        if subentry.subentry_type == SUBENTRY_GROUP:
            if data[CONF_MEMBERS] != list(subentry.data.get(CONF_MEMBERS, [])):
                new_data[CONF_MEMBERS] = data[CONF_MEMBERS]
                members = ", ".join(str(member) for member in data[CONF_MEMBERS])
                changed.append(
                    self._t("change_members", members=members or self._t("none"))
                )
            # A source that doesn't know the effects leaves them as they are
            if has_effects and data[CONF_EFFECTS] != list(
                subentry.data.get(CONF_EFFECTS, [])
            ):
                new_data[CONF_EFFECTS] = data[CONF_EFFECTS]
                names = ", ".join(effect["name"] for effect in data[CONF_EFFECTS])
                changed.append(
                    self._t("change_effects", effects=names or self._t("none"))
                )
        return title, new_data, changed


# The errors of asking a bridge for its lights that the forms have a text for
_DESCRIBE_ERRORS = (
    "describe_unsupported",
    "describe_timeout",
    "describe_incomplete",
    "bridge_outdated",
)


def _describe_error(err: HomeAssistantError) -> str:
    """The form error or abort reason for a bridge that couldn't be asked."""
    if err.translation_key in _DESCRIBE_ERRORS:
        return err.translation_key
    return "bridge_unavailable"


class FastconConfigFlow(_Texts, ConfigFlow, domain=DOMAIN):
    """Set up a mesh: which ESPHome device sends for it, and its key."""

    VERSION = 1

    def __init__(self) -> None:
        # A mesh that is about to be created, while what was left out is shown
        self._new_data: dict[str, Any] = {}
        self._new_described: Described | None = None
        self._new_skipped: list[str] = []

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
        await self._async_load_texts()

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
            skipped: list[str] = []
            given = (user_input.get(CONF_MESH_KEY) or "").strip()
            if step_id == "app_export" and _given_twice(user_input):
                errors["base"] = "export_twice"
            elif step_id == "app_export":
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
                        skipped = export.skipped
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
                    errors["base"] = _describe_error(err)
                else:
                    skipped = described.skipped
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

            if mesh_key is not None and entry is not None:
                # Two entries for one mesh would each send for the same bulbs
                if any(
                    other.data.get(CONF_MESH_KEY) == mesh_key
                    for other in self._async_current_entries()
                    if other.entry_id != entry.entry_id
                ):
                    errors[CONF_MESH_KEY] = "mesh_key_in_use"

            if mesh_key is not None and not errors:
                data = {CONF_BRIDGE: user_input[CONF_BRIDGE], CONF_MESH_KEY: mesh_key}
                if entry is not None:
                    # A title the user gave the mesh is kept. The entry's update
                    # listener reloads it.
                    if entry.title.startswith(_title(entry.data)):
                        return self.async_update_and_abort(
                            entry, title=self._free_title(data, entry), data=data
                        )
                    return self.async_update_and_abort(entry, data=data)
                self._async_abort_entries_match({CONF_MESH_KEY: mesh_key})
                self._new_data = data
                self._new_described = described
                self._new_skipped = skipped
                if skipped:
                    return await self.async_step_confirm()
                return self._create_mesh()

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

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show what the source held that can't be added, before the mesh is made."""
        if user_input is not None:
            return self._create_mesh()
        described = self._new_described or Described()
        return self.async_show_form(
            step_id="confirm",
            data_schema=vol.Schema({}),
            description_placeholders={
                "lights": str(len(described.lights)),
                "groups": str(len(described.groups)),
                "skipped": self._skipped_text(self._new_skipped),
            },
        )

    def _free_title(self, data: Any, entry: ConfigEntry | None = None) -> str:
        """A title that tells this mesh from the others on the same bridge."""
        taken = {
            other.title for other in self._async_current_entries() if other is not entry
        }
        title = _title(data)
        number = 2
        while title in taken:
            title = f"{_title(data)} {number}"
            number += 1
        return title

    def _create_mesh(self) -> ConfigFlowResult:
        described = self._new_described
        return self.async_create_entry(
            title=self._free_title(self._new_data),
            data=self._new_data,
            subentries=_subentries(described) if described else None,
        )


def _title(data: Any) -> str:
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


def _light_ids(entry: ConfigEntry) -> set[int]:
    return {
        subentry.data[CONF_LIGHT_ID]
        for subentry in entry.subentries.values()
        if subentry.subentry_type == SUBENTRY_LIGHT
    }


class FastconOptionsFlow(_Texts, OptionsFlow):
    """The mesh's Configure button: things that add several lights at once."""

    def __init__(self) -> None:
        # What can be imported, by the key it has in the form
        self._importable: dict[str, tuple[str, str, str, dict[str, Any]]] = {}
        # What is in Home Assistant already and differs from what was read, by the
        # same key: (subentry id, new title, new data, the changes in words)
        self._updatable: dict[str, tuple[str, str, dict[str, Any], str]] = {}
        # How many of the things read are in Home Assistant as they were read
        self._unchanged = 0
        # What the source held that can't be added, as text for the form
        self._skipped = ""
        self._session: pairing.PairingSession | None = None
        self._pairing: asyncio.Task[list[FoundBulb]] | None = None
        self._found: list[FoundBulb] = []
        self._search_error = "search_failed"
        # The light whose bulb is being replaced
        self._replacing: ConfigSubentry | None = None

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        # Everything here goes through the bridge, which a mesh that isn't loaded
        # doesn't have
        if self.config_entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="not_loaded")
        await self._async_load_texts()
        return self.async_show_menu(
            step_id="init", menu_options=["pair", "replace", "import", "app_export"]
        )

    def _reserved(self) -> set[int]:
        """Light ids given to bulbs that were paired here and not added as lights."""
        return set(self.config_entry.options.get(CONF_RESERVED_LIGHT_IDS, []))

    def _options(self, reserved: set[int]) -> dict[str, Any]:
        return {
            **self.config_entry.options,
            CONF_RESERVED_LIGHT_IDS: sorted(reserved - _light_ids(self.config_entry)),
        }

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
        return await self._async_search("search", "found")

    async def _async_search(self, step_id: str, next_step_id: str) -> ConfigFlowResult:
        entry = self.config_entry
        if self._pairing is None:
            replacing = self._replacing
            self._session = pairing.PairingSession(
                self.hass,
                entry.runtime_data,
                _light_ids(entry) | self._reserved(),
                replacing.data[CONF_LIGHT_ID] if replacing else None,
            )
            self._pairing = self.hass.async_create_task(self._session.async_run())
        if not self._pairing.done():
            return self.async_show_progress(
                step_id=step_id,
                progress_action=step_id,
                progress_task=self._pairing,
                description_placeholders={"seconds": str(round(pairing.DURATION))},
            )
        try:
            self._found = self._pairing.result()
        except HomeAssistantError as err:
            _LOGGER.debug("The search for bulbs stopped: %s", err)
            if err.translation_key == "bridge_dropped":
                self._search_error = "search_dropped"
            return self.async_show_progress_done(next_step_id="search_failed")

        if self._replacing is None and self._found:
            # These bulbs hold their light ids from now on, whether or not they are
            # added as lights, so the ids are kept aside at once: the form that
            # follows may be closed.
            self.hass.config_entries.async_update_entry(
                entry,
                options=self._options(
                    self._reserved() | {bulb.light_id for bulb in self._found}
                ),
            )
        return self.async_show_progress_done(next_step_id=next_step_id)

    async def async_step_search_failed(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_abort(
            reason=self._search_error,
            description_placeholders={"bridge": self.config_entry.data[CONF_BRIDGE]},
        )

    def _nothing_found(self) -> ConfigFlowResult:
        other_mesh = self._session.other_mesh_count if self._session else 0
        # Bulbs that answered but hold another mesh's key were not reset
        return self.async_abort(
            reason="only_other_meshes" if other_mesh else "no_bulbs_found",
            description_placeholders={"other_mesh": str(other_mesh)},
        )

    async def async_step_found(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add the bulbs that were found as lights."""
        entry = self.config_entry
        if not self._found:
            return self._nothing_found()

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
                        title=self._t("light_title", light_id=bulb.light_id),
                        unique_id=str(bulb.light_id),
                    ),
                )
            # The ones left out stay paired, and keep their light ids
            return self.async_create_entry(data=self._options(self._reserved()))

        def label(bulb: FoundBulb) -> str:
            notes = [bulb.mac]
            if not bulb.kind_known:
                notes.append(
                    self._t("bulb_unknown_type", type=bulb.identity.device_type)
                )
            if not bulb.confirmed:
                notes.append(self._t("bulb_no_answer"))
            title = self._t("light_title", light_id=bulb.light_id)
            return f"{title} ({', '.join(notes)})"

        other_mesh = self._session.other_mesh_count if self._session else 0
        other_mesh_note = ""
        if other_mesh == 1:
            other_mesh_note = "\n\n" + self._t("other_mesh_one")
        elif other_mesh:
            other_mesh_note = "\n\n" + self._t("other_mesh_many", count=other_mesh)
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
                "other_mesh_note": other_mesh_note,
            },
        )

    async def async_step_replace(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick the light whose bulb was replaced or reset, then look for the bulb."""
        entry = self.config_entry
        placeholders = {"bridge": entry.data[CONF_BRIDGE]}
        if not entry.runtime_data.can_listen:
            return self.async_abort(
                reason="listen_unsupported", description_placeholders=placeholders
            )
        lights = sorted(
            (subentry.data[CONF_LIGHT_ID], subentry.title, subentry_id)
            for subentry_id, subentry in entry.subentries.items()
            if subentry.subentry_type == SUBENTRY_LIGHT
        )
        if not lights:
            return self.async_abort(reason="no_lights")
        if user_input is not None:
            self._replacing = entry.subentries[user_input[CONF_LIGHT]]
            return await self.async_step_replace_search()

        schema = vol.Schema(
            {
                vol.Required(CONF_LIGHT): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(
                                value=subentry_id, label=f"{title} (light {light_id})"
                            )
                            for light_id, title, subentry_id in lights
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                )
            }
        )
        return self.async_show_form(
            step_id="replace",
            data_schema=schema,
            description_placeholders={
                **placeholders,
                "seconds": str(round(pairing.DURATION)),
            },
        )

    async def async_step_replace_search(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._async_search("replace_search", "replace_result")

    async def async_step_replace_result(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Say how replacing the bulb went."""
        entry = self.config_entry
        light = self._replacing
        session = self._session
        assert light is not None and session is not None
        light_id: int = light.data[CONF_LIGHT_ID]
        placeholders = {"light": light.title, "light_id": str(light_id)}

        if session.old_bulb_heard:
            return self.async_abort(
                reason="replace_old_bulb_heard", description_placeholders=placeholders
            )
        if session.found_count > 1:
            return self.async_abort(
                reason="replace_several_bulbs",
                description_placeholders={
                    **placeholders,
                    "found": str(session.found_count),
                },
            )
        if not self._found:
            if session.found_count:
                return self.async_abort(
                    reason="replace_too_late", description_placeholders=placeholders
                )
            return self._nothing_found()

        bulb = self._found[0]
        placeholders["group_note"] = await self._async_restore_group(light_id)
        if bulb.kind_known and bulb.kind != light.data[CONF_KIND]:
            # The entry's update listener reloads it
            self.hass.config_entries.async_update_subentry(
                entry, light, data={**light.data, CONF_KIND: bulb.kind}
            )
        return self.async_abort(
            reason="replaced" if bulb.confirmed else "replaced_unconfirmed",
            description_placeholders=placeholders,
        )

    async def _async_restore_group(self, light_id: int) -> str:
        """Write the light's group into its new bulb. Returns a line for the form."""
        entry = self.config_entry
        for subentry in entry.subentries.values():
            if (
                subentry.subentry_type == SUBENTRY_GROUP
                and subentry.data[CONF_GROUP_ID] != 0
                and light_id in subentry.data.get(CONF_MEMBERS, [])
            ):
                try:
                    await entry.runtime_data.async_send_set_group(
                        light_id, subentry.data[CONF_GROUP_ID]
                    )
                except HomeAssistantError as err:
                    _LOGGER.warning(
                        "Could not put light %s back in %s: %s",
                        light_id,
                        subentry.title,
                        err,
                    )
                    return " " + self._t("group_not_restored", group=subentry.title)
                return " " + self._t("group_restored", group=subentry.title)
        return ""

    async def async_step_import(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add the lights and groups the bridge's own YAML declares."""
        entry = self.config_entry
        if user_input is not None:
            return self._apply_picked(user_input)

        placeholders = {"bridge": entry.data[CONF_BRIDGE]}
        try:
            described = await entry.runtime_data.async_describe()
        except HomeAssistantError as err:
            return self.async_abort(
                reason=_describe_error(err), description_placeholders=placeholders
            )
        if described.mesh_key not in (None, entry.data[CONF_MESH_KEY]):
            # Its lights obey another key, so they couldn't be controlled here
            return self.async_abort(
                reason="bridge_other_mesh", description_placeholders=placeholders
            )

        if not self._offer(described, described.skipped):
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
            if _given_twice(user_input):
                errors["base"] = "export_twice"
            else:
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
                if not self._offer(export.described, export.skipped):
                    return self.async_abort(reason="nothing_in_export")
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
            return self._apply_picked(user_input)
        return self._pick_form("app_export_pick", {})

    def _offer(self, described: Described, skipped: list[str]) -> bool:
        """Sort what was read into new, changed and the same as Home Assistant has."""
        existing = {
            subentry.unique_id: (subentry_id, subentry)
            for subentry_id, subentry in self.config_entry.subentries.items()
        }
        self._importable = {}
        self._updatable = {}
        self._unchanged = 0
        self._skipped = self._skipped_text(skipped)
        for item in _described_subentries(described):
            subentry_type, unique_id, title, data = item
            if unique_id not in existing:
                self._importable[unique_id] = item
                continue
            subentry_id, subentry = existing[unique_id]
            title, new_data, changed = self._changes(
                subentry, title, data, described.has_effects
            )
            if changed:
                self._updatable[unique_id] = (
                    subentry_id,
                    title,
                    new_data,
                    ", ".join(changed),
                )
            else:
                self._unchanged += 1
        return bool(self._importable or self._updatable)

    def _pick_form(
        self, step_id: str, placeholders: dict[str, str]
    ) -> ConfigFlowResult:
        """Ask which of the lights and groups on offer to add or change."""

        def number(unique_id: str, data: dict[str, Any]) -> str:
            if unique_id.startswith("group_"):
                return self._t("group_number", group_id=data[CONF_GROUP_ID])
            return self._t("light_number", light_id=data[CONF_LIGHT_ID])

        fields: dict[Any, Any] = {}
        if self._importable:
            fields[vol.Optional(CONF_IMPORT, default=list(self._importable))] = (
                SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(
                                value=unique_id,
                                label=f"{title} ({number(unique_id, data)})",
                            )
                            for _, unique_id, title, data in self._importable.values()
                        ],
                        multiple=True,
                        mode=SelectSelectorMode.LIST,
                    )
                )
            )
        if self._updatable:
            subentries = self.config_entry.subentries
            # Nothing is picked to begin with: what differs may have been changed
            # in Home Assistant on purpose
            fields[vol.Optional(CONF_UPDATE, default=[])] = SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(
                            value=unique_id,
                            label=(
                                f"{subentries[subentry_id].title} "
                                f"({number(unique_id, data)}): {changed}"
                            ),
                        )
                        for unique_id, (
                            subentry_id,
                            _,
                            data,
                            changed,
                        ) in self._updatable.items()
                    ],
                    multiple=True,
                    mode=SelectSelectorMode.LIST,
                )
            )

        notes = self._skipped
        if self._unchanged:
            notes += "\n\n" + self._t("unchanged", count=self._unchanged)
        return self.async_show_form(
            step_id=step_id,
            data_schema=vol.Schema(fields),
            description_placeholders={**placeholders, "notes": notes},
        )

    def _apply_picked(self, user_input: dict[str, Any]) -> ConfigFlowResult:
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
        for key in user_input.get(CONF_UPDATE, []):
            subentry_id, title, data, _ = self._updatable[key]
            self.hass.config_entries.async_update_subentry(
                entry, entry.subentries[subentry_id], title=title, data=data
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
        placeholders = {"effects_error": ""}
        if user_input is not None:
            light_id = int(user_input[CONF_LIGHT_ID])
            taken = any(
                other.unique_id == str(light_id)
                for other in entry.subentries.values()
                if other is not subentry
            )
            effects: list[dict[str, Any]] = []
            try:
                effects = normalize_effects(user_input.get(CONF_EFFECTS))
            except ValueError as err:
                errors[CONF_EFFECTS] = "invalid_effects"
                placeholders["effects_error"] = str(err)
            if taken:
                errors[CONF_LIGHT_ID] = "light_id_taken"
            if not errors:
                title = user_input[CONF_NAME].strip()
                data = {CONF_LIGHT_ID: light_id, CONF_KIND: user_input[CONF_KIND]}
                if effects:
                    data[CONF_EFFECTS] = effects
                if subentry is not None:
                    old_id = subentry.data.get(CONF_LIGHT_ID)
                    if old_id != light_id:
                        _renumber_member(self.hass, entry, old_id, light_id)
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
                vol.Optional(CONF_EFFECTS): ObjectSelector(),
            }
        )
        suggested = user_input
        if suggested is None and subentry is not None:
            suggested = {
                CONF_NAME: subentry.title,
                **subentry.data,
                CONF_EFFECTS: describe_effects(subentry.data.get(CONF_EFFECTS, [])),
            }
        return self.async_show_form(
            step_id=step_id,
            data_schema=self.add_suggested_values_to_schema(schema, suggested),
            errors=errors,
            description_placeholders=placeholders,
        )


def _renumber_member(
    hass: HomeAssistant, entry: ConfigEntry, old_id: int, new_id: int
) -> None:
    """Keep a light in its groups when its light id changes."""
    for group in list(entry.subentries.values()):
        members = group.data.get(CONF_MEMBERS, [])
        if group.subentry_type != SUBENTRY_GROUP or old_id not in members:
            continue
        hass.config_entries.async_update_subentry(
            entry,
            group,
            data={
                **group.data,
                CONF_MEMBERS: sorted(
                    {new_id if member == old_id else member for member in members}
                ),
            },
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
        placeholders = {"effects_error": "", "members_error": ""}
        if user_input is not None:
            group_id = int(user_input[CONF_GROUP_ID])
            unique_id = group_unique_id(group_id)
            members = sorted(
                {int(member) for member in user_input.get(CONF_MEMBERS, [])}
            )
            # A bulb keeps one group number, so it can't follow two numbered groups
            elsewhere = sorted(
                {
                    f"{member} (in {other.title})"
                    for other in entry.subentries.values()
                    if other is not subentry
                    and other.subentry_type == SUBENTRY_GROUP
                    and other.data[CONF_GROUP_ID] != 0
                    for member in other.data.get(CONF_MEMBERS, [])
                    if member in members
                }
            )
            if group_id != 0 and elsewhere:
                errors[CONF_MEMBERS] = "member_in_other_group"
                placeholders["members_error"] = ", ".join(elsewhere)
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
                    CONF_MEMBERS: members,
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
