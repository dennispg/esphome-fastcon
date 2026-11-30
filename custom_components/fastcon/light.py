"""FastCon lights."""

from __future__ import annotations

from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_RGB_COLOR,
    ATTR_WHITE,
    ColorMode,
    LightEntity,
)
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity

from . import FastconConfigEntry
from .const import (
    CONF_KIND,
    CONF_LIGHT_ID,
    DOMAIN,
    KIND_CCT,
    KIND_RGB,
    KIND_RGB_CCT,
    KIND_RGB_WHITE,
    KIND_WHITE,
    SUBENTRY_LIGHT,
)

# The same range the ESPHome component uses (153 to 500 mireds)
MIN_KELVIN = 2000
MAX_KELVIN = 6535
_MIN_MIREDS = 1_000_000 / MAX_KELVIN
_MAX_MIREDS = 1_000_000 / MIN_KELVIN

# What the app sends for white on a bulb with a single white: both whites at half
_WHITE = bytes((0, 0, 0, 0x7F, 0x7F))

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


async def async_setup_entry(
    hass: HomeAssistant,
    entry: FastconConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add one light per light subentry."""
    for subentry_id, subentry in entry.subentries.items():
        if subentry.subentry_type == SUBENTRY_LIGHT:
            async_add_entities(
                [FastconLight(entry, subentry)], config_subentry_id=subentry_id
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
        self._light_id: int = subentry.data[CONF_LIGHT_ID]
        kind: str = subentry.data[CONF_KIND]

        self._attr_unique_id = f"{entry.entry_id}_{self._light_id}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._attr_unique_id)},
            name=subentry.title,
            manufacturer="FastCon",
        )
        self._attr_supported_color_modes = _COLOR_MODES[kind]
        self._attr_color_mode = _FIRST_COLOR_MODE[kind]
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

    @property
    def extra_restore_state_data(self) -> ExtraStoredData:
        return _StoredLight(
            {
                "brightness": self._attr_brightness,
                "color_mode": self._attr_color_mode,
                "rgb_color": self._attr_rgb_color,
                "color_temp_kelvin": self._attr_color_temp_kelvin,
            }
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._bridge.async_add_listener(self.async_write_ha_state))

        if (state := await self.async_get_last_state()) is not None:
            self._attr_is_on = state.state == "on"
        if (extra := await self.async_get_last_extra_data()) is not None:
            self._restore(extra.as_dict())
            # What was restored is taken as what the bulb shows, so a plain "turn on"
            # after a restart leaves the bulb's color alone
            self._shown = self._light_data()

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

    def _light_data(self) -> bytes | None:
        """The 6 light data bytes for the current state, without the on/off bit.

        None when the color isn't known yet (nothing has been picked).
        """
        level = brightness_byte(self._attr_brightness or 255)
        if self._attr_color_mode == ColorMode.RGB:
            if self._attr_rgb_color is None:
                return None
            red, green, blue = self._attr_rgb_color
            return bytes((level, blue, red, green, 0, 0))
        if self._attr_color_mode == ColorMode.COLOR_TEMP:
            if self._attr_color_temp_kelvin is None:
                return None
            warm, cold = white_bytes(self._attr_color_temp_kelvin)
            return bytes((level, 0, 0, 0, warm, cold))
        return bytes((level,)) + _WHITE

    async def async_turn_on(self, **kwargs: Any) -> None:
        brightness = self._attr_brightness
        color_mode = self._attr_color_mode
        rgb_color = self._attr_rgb_color
        color_temp_kelvin = self._attr_color_temp_kelvin

        color_picked = True
        if ATTR_RGB_COLOR in kwargs:
            self._attr_color_mode = ColorMode.RGB
            self._attr_rgb_color = kwargs[ATTR_RGB_COLOR]
        elif ATTR_COLOR_TEMP_KELVIN in kwargs:
            self._attr_color_mode = ColorMode.COLOR_TEMP
            self._attr_color_temp_kelvin = kwargs[ATTR_COLOR_TEMP_KELVIN]
        elif ATTR_WHITE in kwargs:
            self._attr_color_mode = ColorMode.WHITE
            self._attr_brightness = kwargs[ATTR_WHITE]
        else:
            color_picked = False
        if ATTR_BRIGHTNESS in kwargs:
            self._attr_brightness = kwargs[ATTR_BRIGHTNESS]

        shown = self._light_data()
        level = brightness_byte(self._attr_brightness or 255)
        if shown is None or (shown == self._shown and not color_picked):
            # Nothing but the on/off bit changes, or there is no color to send. The
            # short command leaves the bulb's color alone. It isn't used to dim: some
            # bulbs only take its on/off bit.
            light_data = bytes((0x80 | level,))
        else:
            light_data = bytes((0x80 | level,)) + shown[1:]

        try:
            await self._bridge.async_send_light(self._light_id, light_data)
        except Exception:
            # Nothing went out, so the entity keeps showing what it showed
            self._attr_brightness = brightness
            self._attr_color_mode = color_mode
            self._attr_rgb_color = rgb_color
            self._attr_color_temp_kelvin = color_temp_kelvin
            raise

        if len(light_data) > 1:
            self._shown = shown
        self._attr_is_on = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._bridge.async_send_light(self._light_id, bytes((0x00,)))
        self._attr_is_on = False
        self.async_write_ha_state()
