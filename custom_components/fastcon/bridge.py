"""The link to an ESPHome radio bridge (a fastcon controller with bridge: true)."""

from __future__ import annotations

import asyncio
import random
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from homeassistant.const import (
    ATTR_DOMAIN,
    ATTR_SERVICE,
    EVENT_SERVICE_REGISTERED,
    EVENT_SERVICE_REMOVED,
)
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceNotFound

from .const import (
    CONF_EFFECTS,
    CONF_GROUP_ID,
    CONF_KIND,
    CONF_LIGHT_ID,
    CONF_MEMBERS,
    CONFIG_EVENT,
    DESCRIBE_SUFFIX,
    DOMAIN,
    ESPHOME_DOMAIN,
    KIND_CCT,
    KIND_RGB,
    KIND_RGB_CCT,
    KIND_RGB_WHITE,
    KIND_WHITE,
    LISTEN_SUFFIX,
    SEND_RAW_SUFFIX,
    SENT_EVENT,
)
from .effects import normalize_effects
from .protocol import BulbIdentity, CommandEncoder, parse_mesh_key

# Queue keys next to the 1-255 light ids, the same ones the firmware uses, so each
# group and each bulb's set-group command has its own "newest wins" slot
_GROUP_KEY = 0x10000
_SET_GROUP_KEY = 0x20000
_GROUP_ON_KEY = 0x30000
_PAIRING_KEY = 0x40000
_PAIRING_COPIES = 3


DESCRIBE_TIMEOUT = 10.0
# How long to wait for the bridge to say a payload has gone out. A full queue of 100
# takes about 6 seconds to empty, but a command that waits that long is better shown.
SENT_TIMEOUT = 3.0


@dataclass
class Described:
    """The lights and groups an ESPHome device declares, as subentry data."""

    # Each is (title, data)
    lights: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    groups: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    # The key those lights are controlled with, as 8 hex characters. None from a
    # device that has no key, or whose firmware doesn't report it.
    mesh_key: str | None = None


def _kind(event: dict[str, Any]) -> str:
    """The bulb type for the component's three supports_* options."""
    rgb = event.get("rgb") == "1"
    white = event.get("white") == "1"
    color_temperature = white and event.get("color_temperature") == "1"
    if rgb and color_temperature:
        return KIND_RGB_CCT
    if rgb and white:
        return KIND_RGB_WHITE
    if rgb:
        return KIND_RGB
    if color_temperature:
        return KIND_CCT
    return KIND_WHITE


def parse_described(events: list[dict[str, Any]]) -> Described:
    """Turn a device's esphome.fastcon_config events into subentry data.

    Anything that doesn't read as expected is left out.
    """
    described = Described()
    effects: dict[int, list[dict[str, Any]]] = {}
    for event in events:
        try:
            kind = event.get("type")
            name = str(event.get("name") or "").strip()
            if kind == "light":
                light_id = int(event["light_id"])
                described.lights.append(
                    (
                        name or f"Light {light_id}",
                        {CONF_LIGHT_ID: light_id, CONF_KIND: _kind(event)},
                    )
                )
            elif kind == "group":
                group_id = int(event["group_id"])
                members = sorted(
                    int(member)
                    for member in event.get("members", "").split(",")
                    if member
                )
                described.groups.append(
                    (
                        name or f"Group {group_id}",
                        {
                            CONF_GROUP_ID: group_id,
                            CONF_KIND: _kind(event),
                            CONF_MEMBERS: members,
                            CONF_EFFECTS: effects.setdefault(group_id, []),
                        },
                    )
                )
            elif kind == "effect":
                effects.setdefault(int(event["group_id"]), []).append(
                    {
                        "name": name,
                        "mode": event.get("mode"),
                        "speed": int(event["speed"]),
                        "steps": list(bytes.fromhex(event["steps"])),
                    }
                )
            elif kind == "done" and "mesh_key" in event:
                described.mesh_key = parse_mesh_key(str(event["mesh_key"])).hex()
        except (KeyError, ValueError):
            continue

    for _, data in described.groups:
        try:
            data[CONF_EFFECTS] = normalize_effects(_unique_names(data[CONF_EFFECTS]))
        except ValueError:
            data[CONF_EFFECTS] = []
    return described


def _unique_names(effects: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """ESPHome allows two effects with one name; the first keeps it here."""
    seen: set[str] = set()
    unique = []
    for effect in effects:
        if effect["name"] and effect["name"] not in seen:
            seen.add(effect["name"])
            unique.append(effect)
    return unique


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
        # Whether the bridge reports deliveries. Older firmware doesn't, so sends only
        # wait for a report once one has been seen, and stop waiting if one goes missing.
        self._reports_sent = False
        # The sends waiting for a report, by queue key
        self._pending: dict[int, asyncio.Future[bool]] = {}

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

        # The device reports its name with hyphens; its actions use underscores
        @callback
        def sent(event: Event) -> None:
            if str(event.data.get("device", "")).replace("-", "_") != self.name:
                return
            self._reports_sent = True
            try:
                key = int(event.data["key"])
            except (KeyError, ValueError):
                return
            pending = self._pending.pop(key, None)
            if pending is not None and not pending.done():
                pending.set_result(event.data.get("result") != "dropped")

        self._unsubscribe.append(self._hass.bus.async_listen(SENT_EVENT, sent))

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

    @property
    def can_listen(self) -> bool:
        """Whether the ESPHome device can report what it hears (it has a tracker)."""
        return self._hass.services.has_service(
            ESPHOME_DOMAIN, f"{self.name}{LISTEN_SUFFIX}"
        )

    async def async_listen(self, seconds: int) -> None:
        """Have the device report FastCon advertisements for a while.

        They arrive as esphome.fastcon_advertisement events.
        """
        await self._hass.services.async_call(
            ESPHOME_DOMAIN,
            f"{self.name}{LISTEN_SUFFIX}",
            {"seconds": seconds},
            blocking=True,
        )

    async def async_send_pairing_scan(self) -> None:
        """Ask bulbs that belong to no mesh to identify themselves."""
        await self._async_send_repeated(self._encoder.pairing_scan())

    async def async_send_pairing_assign(
        self, bulb: BulbIdentity, light_id: int
    ) -> None:
        """Give a bulb a light id and this mesh's key."""
        # Its own queue slots, so answers to different bulbs don't replace each other
        await self._async_send_repeated(
            self._encoder.pairing_assign(bulb, light_id), light_id
        )

    @property
    def mesh_key(self) -> bytes:
        return self._encoder.mesh_key

    def heartbeat(self, frame: bytes) -> int | None:
        """The light id if frame is a heartbeat from a bulb of this mesh."""
        return self._encoder.heartbeat(frame)

    async def _async_send_repeated(self, payload: bytes, slot: int = 0) -> None:
        # Pairing shares the radio with listening, so each packet goes out a few
        # times. Separate queue slots keep the copies from replacing each other.
        for copy in range(_PAIRING_COPIES):
            await self._async_send(
                _PAIRING_KEY + slot * _PAIRING_COPIES + copy, payload
            )

    async def async_describe(self, timeout: float = DESCRIBE_TIMEOUT) -> Described:
        """Ask the ESPHome device which lights and groups its YAML declares."""
        service = f"{self.name}{DESCRIBE_SUFFIX}"
        if not self._hass.services.has_service(ESPHOME_DOMAIN, service):
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="describe_unsupported",
                translation_placeholders={"bridge": self.name},
            )

        # The device repeats this number in its answers, which tells them apart from
        # answers to anyone else's request
        request = random.randrange(1, 2**31)
        events: list[dict[str, Any]] = []
        done = asyncio.Event()

        @callback
        def received(event: Event) -> None:
            if event.data.get("request") != str(request):
                return
            events.append(dict(event.data))
            if event.data.get("type") == "done":
                done.set()

        unsubscribe = self._hass.bus.async_listen(CONFIG_EVENT, received)
        try:
            await self._hass.services.async_call(
                ESPHOME_DOMAIN, service, {"request": request}, blocking=True
            )
            async with asyncio.timeout(timeout):
                await done.wait()
        except TimeoutError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="describe_timeout",
                translation_placeholders={"bridge": self.name},
            ) from err
        finally:
            unsubscribe()
        return parse_described(events)

    async def _async_send(self, key: int, payload: bytes) -> None:
        """Hand a payload to the bridge and, if it reports deliveries, wait for that.

        A newer payload under the same key replaces this one on the bridge, so one
        report settles every send that is waiting on the key.
        """
        pending = None
        if self._reports_sent:
            pending = self._pending.get(key)
            if pending is None:
                pending = self._pending[key] = self._hass.loop.create_future()
        await self._async_call_send(key, payload)
        if pending is None:
            return
        try:
            async with asyncio.timeout(SENT_TIMEOUT):
                sent = await asyncio.shield(pending)
        except TimeoutError:
            # No report: carry on as with firmware that sends none, until one arrives
            if self._pending.get(key) is pending:
                del self._pending[key]
            self._reports_sent = False
            return
        if not sent:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="bridge_queue_full",
                translation_placeholders={"bridge": self.name},
            )

    async def _async_call_send(self, key: int, payload: bytes) -> None:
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
