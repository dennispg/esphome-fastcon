"""FastCon lights: single bulbs and groups."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_EFFECT,
    ATTR_RGB_COLOR,
    ATTR_WHITE,
    EFFECT_OFF,
    ColorMode,
    LightEntity,
    LightEntityFeature,
)
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity

from . import FastconConfigEntry
from .const import (
    CONF_EFFECTS,
    CONF_GROUP_ID,
    CONF_KIND,
    CONF_LIGHT_ID,
    CONF_MEMBERS,
    DOMAIN,
    KIND_CCT,
    KIND_RGB,
    KIND_RGB_CCT,
    KIND_RGB_WHITE,
    KIND_WHITE,
    SUBENTRY_GROUP,
    SUBENTRY_LIGHT,
)
from .effects import MODE_FLASH

_LOGGER = logging.getLogger(__name__)

# The same range the ESPHome component uses (153 to 500 mireds)
MIN_KELVIN = 2000
MAX_KELVIN = 6535
_MIN_MIREDS = 1_000_000 / MAX_KELVIN
_MAX_MIREDS = 1_000_000 / MIN_KELVIN
# Warm and cold white in equal parts
NEUTRAL_KELVIN = round(2_000_000 / (_MIN_MIREDS + _MAX_MIREDS))

# What the app sends for white on a bulb with a single white: both whites at half
_WHITE = bytes((0, 0, 0, 0x7F, 0x7F))
_OFF = bytes((0x00,))

_COLOR_MODES: dict[str, set[ColorMode]] = {
    KIND_RGB_CCT: {ColorMode.RGB, ColorMode.COLOR_TEMP},
    KIND_RGB_WHITE: {ColorMode.RGB, ColorMode.WHITE},
    KIND_RGB: {ColorMode.RGB},
    KIND_CCT: {ColorMode.COLOR_TEMP},
    KIND_WHITE: {ColorMode.BRIGHTNESS},
}
_FIRST_COLOR_MODE: dict[str, ColorMode] = {
    KIND_RGB_CCT: ColorMode.RGB,
    KIND_RGB_WHITE: ColorMode.RGB,
    KIND_RGB: ColorMode.RGB,
    KIND_CCT: ColorMode.COLOR_TEMP,
    KIND_WHITE: ColorMode.BRIGHTNESS,
}
# The white a bulb is given when a full command is needed and no color is known
_DEFAULT_COLOR_MODE: dict[str, ColorMode] = {
    KIND_RGB_CCT: ColorMode.COLOR_TEMP,
    KIND_RGB_WHITE: ColorMode.WHITE,
    KIND_RGB: ColorMode.RGB,
    KIND_CCT: ColorMode.COLOR_TEMP,
    KIND_WHITE: ColorMode.BRIGHTNESS,
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: FastconConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add one light per light or group subentry."""
    for subentry_id, subentry in entry.subentries.items():
        if subentry.subentry_type == SUBENTRY_LIGHT:
            entity: FastconLight = FastconLight(entry, subentry)
        elif subentry.subentry_type == SUBENTRY_GROUP:
            entity = FastconGroup(entry, subentry)
        else:
            continue
        async_add_entities([entity], config_subentry_id=subentry_id)


def subentry_device_info(subentry: ConfigSubentry) -> DeviceInfo:
    """The device of a light or group. Its identity doesn't depend on its number."""
    return DeviceInfo(
        identifiers={(DOMAIN, subentry.subentry_id)},
        name=subentry.title,
        manufacturer="FastCon",
    )


def brightness_byte(brightness: int) -> int:
    """Home Assistant's 1-255 brightness as the bulb's 1-127."""
    return max(1, min(127, round(brightness * 127 / 255)))


def white_bytes(kelvin: int) -> tuple[int, int]:
    """Warm and cold white levels for a color temperature.

    The mix is linear in mireds, scaled so the stronger of the two is at full.
    """
    mireds = max(_MIN_MIREDS, min(_MAX_MIREDS, 1_000_000 / kelvin))
    warm = (mireds - _MIN_MIREDS) / (_MAX_MIREDS - _MIN_MIREDS)
    cold = 1 - warm
    scale = 255 / max(warm, cold)
    return round(warm * scale), round(cold * scale)


class _StoredLight(ExtraStoredData):
    """What a light keeps over a restart.

    Home Assistant's own saved state drops the brightness and color of a light that
    is off, so they are saved here.
    """

    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data

    def as_dict(self) -> dict[str, Any]:
        return self._data


class FastconLight(LightEntity, RestoreEntity):
    """One bulb. Commands are broadcast and never confirmed, so the state is assumed."""

    _attr_assumed_state = True
    _attr_has_entity_name = True
    _attr_name = None
    _attr_should_poll = False
    _attr_min_color_temp_kelvin = MIN_KELVIN
    _attr_max_color_temp_kelvin = MAX_KELVIN

    def __init__(self, entry: FastconConfigEntry, subentry: ConfigSubentry) -> None:
        self._bridge = entry.runtime_data
        self._light_id: int = subentry.data.get(CONF_LIGHT_ID, 0)
        self._kind: str = subentry.data[CONF_KIND]

        self._attr_unique_id = subentry.subentry_id
        self._attr_device_info = subentry_device_info(subentry)
        self._attr_supported_color_modes = _COLOR_MODES[self._kind]
        self._attr_color_mode = _FIRST_COLOR_MODE[self._kind]
        self._attr_is_on = False
        self._attr_brightness = 255
        self._attr_rgb_color = None
        self._attr_color_temp_kelvin = None
        # Brightness and color the bulb is believed to show (the 6 light data bytes
        # without the on/off bit), or None when that isn't known
        self._shown: bytes | None = None

    @property
    def available(self) -> bool:
        return self._bridge.available

    def _stored(self) -> dict[str, Any]:
        return {
            "is_on": self._attr_is_on,
            "brightness": self._attr_brightness,
            "color_mode": self._attr_color_mode,
            "rgb_color": self._attr_rgb_color,
            "color_temp_kelvin": self._attr_color_temp_kelvin,
        }

    @property
    def extra_restore_state_data(self) -> ExtraStoredData:
        return _StoredLight(self._stored())

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._bridge.async_add_listener(self.async_write_ha_state))
        self._async_register()

        extra = await self.async_get_last_extra_data()
        stored = extra.as_dict() if extra is not None else {}
        if (state := await self.async_get_last_state()) is not None:
            if state.state in ("on", "off"):
                self._attr_is_on = state.state == "on"
            elif isinstance(stored.get("is_on"), bool):
                # Home Assistant stopped while the bridge was away
                self._attr_is_on = stored["is_on"]
        if extra is not None:
            self._restore(stored)
            # What was restored is taken as what the bulb shows, so a plain "turn on"
            # after a restart leaves the bulb's color alone
            self._shown = self._light_data(self._stored())

    @callback
    def _async_register(self) -> None:
        """Let groups find this bulb's entity."""
        self._bridge.lights[self._light_id] = self

        @callback
        def unregister() -> None:
            if self._bridge.lights.get(self._light_id) is self:
                del self._bridge.lights[self._light_id]

        self.async_on_remove(unregister)

    @callback
    def _restore(self, stored: dict[str, Any]) -> None:
        if isinstance(brightness := stored.get("brightness"), int):
            self._attr_brightness = max(1, min(255, brightness))
        # The bulb's kind may have been changed since this was saved
        if (mode := stored.get("color_mode")) in self._attr_supported_color_modes:
            self._attr_color_mode = ColorMode(mode)
        rgb = stored.get("rgb_color")
        if isinstance(rgb, (list, tuple)) and len(rgb) == 3:
            self._attr_rgb_color = (int(rgb[0]), int(rgb[1]), int(rgb[2]))
        if isinstance(kelvin := stored.get("color_temp_kelvin"), int):
            self._attr_color_temp_kelvin = kelvin

    @staticmethod
    def _light_data(values: dict[str, Any]) -> bytes | None:
        """The 6 light data bytes for these values, without the on/off bit.

        None when the color isn't known yet (nothing has been picked).
        """
        level = brightness_byte(values["brightness"] or 255)
        if values["color_mode"] == ColorMode.RGB:
            if values["rgb_color"] is None:
                return None
            red, green, blue = values["rgb_color"]
            return bytes((level, blue, red, green, 0, 0))
        if values["color_mode"] == ColorMode.COLOR_TEMP:
            if values["color_temp_kelvin"] is None:
                return None
            warm, cold = white_bytes(values["color_temp_kelvin"])
            return bytes((level, 0, 0, 0, warm, cold))
        return bytes((level,)) + _WHITE

    def _with_default_color(self, values: dict[str, Any]) -> dict[str, Any]:
        """These values with the bulb type's white, for when no color is known."""
        mode = _DEFAULT_COLOR_MODE[self._kind]
        values = {**values, "color_mode": mode}
        if mode == ColorMode.RGB:
            values["rgb_color"] = (255, 255, 255)
        elif mode == ColorMode.COLOR_TEMP:
            values["color_temp_kelvin"] = NEUTRAL_KELVIN
        return values

    def _needs_full_command(self, kwargs: dict[str, Any]) -> bool:
        """Whether a turn-on with no color known has to set one anyway."""
        # Some bulbs only take the on/off bit of the short command, so a brightness
        # needs the full one
        return ATTR_BRIGHTNESS in kwargs

    async def _async_send(self, light_data: bytes) -> None:
        await self._bridge.async_send_light(self._light_id, light_data)

    @callback
    def _async_sent(self, light_data: bytes) -> None:
        """A command has gone out and the entity shows its result."""

    async def async_turn_on(self, **kwargs: Any) -> None:
        # Worked out apart from the entity, which only changes once the command has
        # gone out. Another command may be on its way at the same time.
        values = self._stored()
        color_picked = True
        if ATTR_RGB_COLOR in kwargs:
            values["color_mode"] = ColorMode.RGB
            values["rgb_color"] = kwargs[ATTR_RGB_COLOR]
        elif ATTR_COLOR_TEMP_KELVIN in kwargs:
            values["color_mode"] = ColorMode.COLOR_TEMP
            values["color_temp_kelvin"] = kwargs[ATTR_COLOR_TEMP_KELVIN]
        elif ATTR_WHITE in kwargs:
            values["color_mode"] = ColorMode.WHITE
            values["brightness"] = kwargs[ATTR_WHITE]
        else:
            color_picked = False
        if ATTR_BRIGHTNESS in kwargs:
            values["brightness"] = kwargs[ATTR_BRIGHTNESS]

        shown = self._light_data(values)
        if shown is None and self._needs_full_command(kwargs):
            values = self._with_default_color(values)
            shown = self._light_data(values)
            color_picked = True

        level = brightness_byte(values["brightness"] or 255)
        if shown is None or (shown == self._shown and not color_picked):
            # Nothing but the on/off bit changes, or there is no color to send. The
            # short command leaves the bulb's color alone. It isn't used to dim: some
            # bulbs only take its on/off bit.
            light_data = bytes((0x80 | level,))
        else:
            light_data = bytes((0x80 | level,)) + shown[1:]

        # If this fails nothing went out, and the entity keeps showing what it showed
        await self._async_send(light_data)

        self._attr_brightness = values["brightness"]
        self._attr_color_mode = values["color_mode"]
        self._attr_rgb_color = values["rgb_color"]
        self._attr_color_temp_kelvin = values["color_temp_kelvin"]
        if len(light_data) > 1:
            self._shown = shown
        self._attr_is_on = True
        self._async_sent(light_data)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_send(_OFF)
        self._attr_is_on = False
        self._async_sent(_OFF)
        self.async_write_ha_state()

    @callback
    def async_mirror(self, group: FastconLight, light_data: bytes) -> None:
        """Show what a group command just did to this bulb. Nothing is sent."""
        if light_data == _OFF:
            self._attr_is_on = False
        elif len(light_data) == 1:
            # A plain on: the bulb kept its color and took the group's brightness
            self._attr_is_on = True
            self._attr_brightness = group.brightness
            if self._shown is not None:
                self._shown = bytes((light_data[0] & 0x7F,)) + self._shown[1:]
        else:
            self._attr_is_on = True
            self._attr_brightness = group.brightness
            self._shown = bytes((light_data[0] & 0x7F,)) + light_data[1:]
            # A color this bulb's entity can't show is left as it was
            if group.color_mode in self._attr_supported_color_modes:
                self._attr_color_mode = group.color_mode
                self._attr_rgb_color = group.rgb_color
                self._attr_color_temp_kelvin = group.color_temp_kelvin
        self.async_write_ha_state()

    @callback
    def async_mirror_effect(self) -> None:
        """Show that a group started an effect on this bulb. Nothing is sent."""
        self._attr_is_on = True
        # The bulb no longer shows its steady color, so its next one goes out in full
        self._shown = None
        self.async_write_ha_state()


class FastconGroup(FastconLight):
    """A group: one broadcast that every bulb in it obeys at the same instant."""

    def __init__(self, entry: FastconConfigEntry, subentry: ConfigSubentry) -> None:
        super().__init__(entry, subentry)
        self._group_id: int = subentry.data[CONF_GROUP_ID]
        self._members: list[int] = list(subentry.data.get(CONF_MEMBERS, []))
        self._effects: dict[str, dict[str, Any]] = {
            effect["name"]: effect for effect in subentry.data.get(CONF_EFFECTS, [])
        }
        if self._effects:
            self._attr_supported_features = LightEntityFeature.EFFECT
            self._attr_effect_list = [EFFECT_OFF, *self._effects]
            self._attr_effect = EFFECT_OFF

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self._effect_running():
            # Ending the restored effect takes a full color command
            self._shown = None

    @callback
    def _async_register(self) -> None:
        """A group isn't a bulb, so it has nothing to register."""

    def _stored(self) -> dict[str, Any]:
        return {**super()._stored(), "effect": self._attr_effect}

    @callback
    def _restore(self, stored: dict[str, Any]) -> None:
        super()._restore(stored)
        # Not sent again: the bulbs are still running it if they were
        if stored.get("effect") in self._effects:
            self._attr_effect = stored["effect"]

    def _member_lights(self) -> list[FastconLight]:
        lights = self._bridge.lights
        # Group 0 reaches every bulb, so without members it is shown on all of them
        if not self._members and self._group_id == 0:
            return list(lights.values())
        return [lights[member] for member in self._members if member in lights]

    async def _async_send(self, light_data: bytes) -> None:
        await self._bridge.async_send_group(self._group_id, light_data)

    @callback
    def _async_sent(self, light_data: bytes) -> None:
        for member in self._member_lights():
            member.async_mirror(self, light_data)

    def _needs_full_command(self, kwargs: dict[str, Any]) -> bool:
        # The short command doesn't end an effect either
        return super()._needs_full_command(kwargs) or self._effect_running()

    def _effect_running(self) -> bool:
        return self._attr_effect in self._effects

    async def _async_start_effect(self, name: str) -> None:
        effect = self._effects[name]
        await self._bridge.async_send_scene(
            self._group_id,
            effect["mode"] == MODE_FLASH,
            effect["speed"],
            effect["steps"],
        )
        self._attr_effect = name
        self._attr_is_on = True
        # The bulbs no longer show the steady color, so the next one goes out in full
        self._shown = None
        for member in self._member_lights():
            member.async_mirror_effect()
        self.async_write_ha_state()

    async def async_turn_on(self, **kwargs: Any) -> None:
        effect = kwargs.pop(ATTR_EFFECT, None)
        if effect is not None and effect != EFFECT_OFF:
            if effect not in self._effects:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="unknown_effect",
                    translation_placeholders={"effect": effect},
                )
            if kwargs:
                # The bulbs run an effect at their own brightness and colors
                _LOGGER.warning(
                    "%s: %s can't be combined with the effect %s and was left out",
                    self.entity_id,
                    ", ".join(sorted(kwargs)),
                    effect,
                )
            await self._async_start_effect(effect)
            return

        if self._effect_running() and effect is None and not kwargs:
            # Turned back on with the effect still selected: start it again
            await self._async_start_effect(self._attr_effect)
            return

        # A steady color or brightness ends the effect on the bulbs. With no color
        # known, that takes the bulb type's white: a short "on" would leave it running.
        await super().async_turn_on(**kwargs)
        if self._effects:
            self._attr_effect = EFFECT_OFF
            self.async_write_ha_state()
