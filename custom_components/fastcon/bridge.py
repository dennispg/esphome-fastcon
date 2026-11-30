"""The link to an ESPHome radio bridge (a fastcon controller with bridge: true)."""

from __future__ import annotations

import random
from collections.abc import Callable
from typing import Any

from homeassistant.const import (
    ATTR_DOMAIN,
    ATTR_SERVICE,
    EVENT_SERVICE_REGISTERED,
    EVENT_SERVICE_REMOVED,
)
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceNotFound

from .const import DOMAIN, ESPHOME_DOMAIN, SEND_RAW_SUFFIX
from .protocol import CommandEncoder

# Queue keys next to the 1-255 light ids, the same ones the firmware uses, so each
# group and each bulb's set-group command has its own "newest wins" slot
_GROUP_KEY = 0x10000
_SET_GROUP_KEY = 0x20000
_GROUP_ON_KEY = 0x30000


def bridge_names(hass: HomeAssistant) -> list[str]:
    """The ESPHome devices that currently offer the radio bridge action."""
    return sorted(
        service.removesuffix(SEND_RAW_SUFFIX)
        for service in hass.services.async_services_for_domain(ESPHOME_DOMAIN)
        if service.endswith(SEND_RAW_SUFFIX)
    )


class FastconBridge:
    """Encodes commands for one mesh and sends them through one ESPHome device."""

    def __init__(self, hass: HomeAssistant, name: str, mesh_key: bytes) -> None:
        self._hass = hass
        self.name = name
        self._service = f"{name}{SEND_RAW_SUFFIX}"
        # Starts at a random number, so a restart doesn't replay the numbers just used
        self._encoder = CommandEncoder(mesh_key, random.randrange(1, 255))
        # The single-bulb light entities by light id, so a group can show its result
        # on its members
        self.lights: dict[int, Any] = {}
        self._listeners: list[Callable[[], None]] = []
        self._unsubscribe: list[CALLBACK_TYPE] = []

    @property
    def available(self) -> bool:
        """Whether the ESPHome device's action exists right now."""
        return self._hass.services.has_service(ESPHOME_DOMAIN, self._service)

    @callback
    def async_start(self) -> None:
        """Follow the action appearing and disappearing."""

        @callback
        def is_bridge_service(data: dict) -> bool:
            return (
                data[ATTR_DOMAIN] == ESPHOME_DOMAIN
                and data[ATTR_SERVICE] == self._service
            )

        @callback
        def changed(_: Event) -> None:
            for listener in list(self._listeners):
                listener()

        self._unsubscribe = [
            self._hass.bus.async_listen(event, changed, event_filter=is_bridge_service)
            for event in (EVENT_SERVICE_REGISTERED, EVENT_SERVICE_REMOVED)
        ]

    @callback
    def async_stop(self) -> None:
        """Stop following the action."""
        for unsubscribe in self._unsubscribe:
            unsubscribe()
        self._unsubscribe = []

    @callback
    def async_add_listener(self, listener: Callable[[], None]) -> CALLBACK_TYPE:
        """Call listener when the bridge becomes available or unavailable."""
        self._listeners.append(listener)

        @callback
        def remove() -> None:
            self._listeners.remove(listener)

        return remove

    async def async_send_light(self, light_id: int, light_data: bytes) -> None:
        """Send a command to one bulb.

        The bulb's id is the queue key: on the bridge, a newer command for the same
        bulb replaces an older one that hasn't gone out yet.
        """
        await self._async_send(light_id, self._encoder.single(light_id, light_data))

    async def async_send_group(self, group_id: int, light_data: bytes) -> None:
        """Send one command that every bulb in the group obeys."""
        await self._async_send(
            _GROUP_KEY + group_id, self._encoder.group(group_id, light_data)
        )

    async def async_send_scene(
        self, group_id: int, flash: bool, speed: int, steps: list[int]
    ) -> None:
        """Start a built-in effect on a group. The bulbs then run it by themselves."""
        # The bulbs have to be on first: a group "on" at full brightness, which keeps
        # their color. It has its own queue slot so the effect doesn't replace it.
        await self._async_send(
            _GROUP_ON_KEY + group_id, self._encoder.group(group_id, bytes((0xFF,)))
        )
        await self._async_send(
            _GROUP_KEY + group_id,
            self._encoder.scene(group_id, flash, speed, steps),
        )

    async def async_send_set_group(self, light_id: int, group_id: int) -> None:
        """Store a group number in one bulb (0 takes it out of its group)."""
        await self._async_send(
            _SET_GROUP_KEY + light_id, self._encoder.set_group(light_id, group_id)
        )

    async def _async_send(self, key: int, payload: bytes) -> None:
        try:
            await self._hass.services.async_call(
                ESPHOME_DOMAIN,
                self._service,
                {"key": key, "data": payload.hex()},
                blocking=True,
            )
        except ServiceNotFound as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="bridge_unavailable",
                translation_placeholders={"bridge": self.name},
            ) from err
