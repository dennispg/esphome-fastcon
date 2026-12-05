"""The link to an ESPHome radio bridge (a fastcon controller with bridge: true)."""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_DOMAIN,
    ATTR_SERVICE,
    EVENT_HOMEASSISTANT_STARTED,
    EVENT_SERVICE_REGISTERED,
    EVENT_SERVICE_REMOVED,
)
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceNotFound
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir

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
    MIN_BRIDGE_PROTOCOL,
    SEND_RAW_SUFFIX,
    SENT_EVENT,
)
from .effects import normalize_effects
from .protocol import BulbIdentity, CommandEncoder, parse_mesh_key

_LOGGER = logging.getLogger(__name__)

# Queue keys next to the 1-255 light ids, the same ones the firmware uses, so each
# group and each bulb's set-group command has its own "newest wins" slot
_GROUP_KEY = 0x10000
_SET_GROUP_KEY = 0x20000
_GROUP_ON_KEY = 0x30000
_PAIRING_KEY = 0x40000
_LIGHT_ON_KEY = 0x50000
_PAIRING_COPIES = 3
_MAX_SEQ = 0x7FFFFFFF

# Where the ESPHome integration keeps a device's own name in its config entry
_ESPHOME_DEVICE_NAME = "device_name"

DESCRIBE_TIMEOUT = 10.0
# How long to wait for the bridge to say a payload has gone out. A full queue of 100
# takes about 6 seconds to empty, but a command that waits that long is better shown.
SENT_TIMEOUT = 3.0
# How long an effect waits behind the "on" before it, when the bridge's reports
# can't be waited for
SCENE_DELAY = 0.3


@dataclass
class Described:
    """The lights and groups an ESPHome device or an app export declares."""

    # Each is (title, data), the data being a subentry's
    lights: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    groups: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    # The key those lights are controlled with, as 8 hex characters. None from a
    # device that has no key, or whose firmware doesn't report it.
    mesh_key: str | None = None
    # One line for each thing that was left out, saying why
    skipped: list[str] = field(default_factory=list)
    # False when the device said it sent more than arrived
    complete: bool = True
    # Whether the source knows the groups' effects (the app's exports don't)
    has_effects: bool = True
    # The version the device says its actions and events have. None if it didn't.
    protocol: int | None = None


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
    light_ids: set[int] = set()
    group_ids: set[int] = set()
    # How many light and group events arrived, readable or not
    received = {"light": 0, "group": 0}
    for event in events:
        kind = event.get("type")
        if kind in received:
            received[kind] += 1
        try:
            name = str(event.get("name") or "").strip()
            if kind == "light":
                light_id = int(event["light_id"])
                title = name or f"Light {light_id}"
                # ESPHome allows two lights with one light ID; the first keeps it
                if light_id in light_ids:
                    described.skipped.append(
                        f"{title}: light ID {light_id} is used twice"
                    )
                    continue
                light_ids.add(light_id)
                described.lights.append(
                    (title, {CONF_LIGHT_ID: light_id, CONF_KIND: _kind(event)})
                )
            elif kind == "group":
                group_id = int(event["group_id"])
                title = name or f"Group {group_id}"
                members = sorted(
                    {
                        int(member)
                        for member in event.get("members", "").split(",")
                        if member
                    }
                )
                if group_id in group_ids:
                    described.skipped.append(
                        f"{title}: group ID {group_id} is used twice"
                    )
                    continue
                group_ids.add(group_id)
                described.groups.append(
                    (
                        title,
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
            elif kind == "done":
                described.protocol = _protocol(event)
                if "mesh_key" in event:
                    described.mesh_key = parse_mesh_key(str(event["mesh_key"])).hex()
                for counted in ("light", "group"):
                    if f"{counted}s" in event:
                        described.complete &= (
                            int(event[f"{counted}s"]) == received[counted]
                        )
        except (AttributeError, KeyError, TypeError, ValueError):
            _LOGGER.debug("Left out a %s report that can't be read", kind)
            continue

    for title, data in described.groups:
        usable: list[dict[str, Any]] = []
        for effect in _unique_names(data[CONF_EFFECTS]):
            # One effect that can't be used doesn't take the others with it
            try:
                usable.extend(normalize_effects([effect]))
            except ValueError as err:
                described.skipped.append(f"an effect of {title}: {err}")
        data[CONF_EFFECTS] = usable
    return described


def _protocol(data: Any) -> int:
    """The version a bridge's event says it has. Before it said so, that was 0."""
    try:
        return int(data["protocol"])
    except (KeyError, TypeError, ValueError):
        return 0


def outdated_issue_id(entry_id: str) -> str:
    """The repair issue for a mesh whose bridge runs firmware that is too old."""
    return f"bridge_outdated_{entry_id}"


def _unique_names(effects: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """ESPHome allows two effects with one name; the first keeps it here."""
    seen: set[str] = set()
    unique = []
    for effect in effects:
        if effect["name"] and effect["name"] not in seen:
            seen.add(effect["name"])
            unique.append(effect)
    return unique


def _esphome_entry(hass: HomeAssistant, name: str) -> ConfigEntry | None:
    """The ESPHome integration's config entry for the device."""
    for entry in hass.config_entries.async_entries(ESPHOME_DOMAIN):
        device = entry.data.get(_ESPHOME_DEVICE_NAME)
        # The device's name has hyphens where its actions have underscores
        if isinstance(device, str) and device.replace("-", "_") == name:
            return entry
    return None


def _esphome_data(hass: HomeAssistant, name: str) -> Any | None:
    """What the ESPHome integration holds for the device while its entry is loaded."""
    return getattr(_esphome_entry(hass, name), "runtime_data", None)


def missing_issue_id(entry_id: str) -> str:
    """The repair issue for a mesh whose bridge isn't among the ESPHome devices."""
    return f"bridge_missing_{entry_id}"


def _connected(hass: HomeAssistant, name: str) -> bool | None:
    """Whether the ESPHome device is connected. None when that can't be told."""
    available = getattr(_esphome_data(hass, name), "available", None)
    return available if isinstance(available, bool) else None


def bridge_names(hass: HomeAssistant) -> list[str]:
    """The ESPHome devices that offer the radio bridge action and are connected.

    Home Assistant keeps a device's actions while it is offline, so the action
    alone doesn't say that the device can be reached.
    """
    return sorted(
        name
        for service in hass.services.async_services_for_domain(ESPHOME_DOMAIN)
        if service.endswith(SEND_RAW_SUFFIX)
        and _connected(hass, name := service.removesuffix(SEND_RAW_SUFFIX)) is not False
    )


class FastconBridge:
    """Encodes commands for one mesh and sends them through one ESPHome device."""

    def __init__(
        self,
        hass: HomeAssistant,
        name: str,
        mesh_key: bytes,
        entry_id: str | None = None,
    ) -> None:
        self._hass = hass
        self.name = name
        # The mesh's config entry, which a repair issue about the bridge is filed for
        self._entry_id = entry_id
        # The version the bridge's firmware last said it has. None until it has.
        self.protocol: int | None = None
        self._service = f"{name}{SEND_RAW_SUFFIX}"
        # Starts at a random number, so a restart doesn't replay the numbers just used
        self._encoder = CommandEncoder(mesh_key, random.randrange(1, 255))
        # The single-bulb light entities by light id, so a group can show its result
        # on its members
        self.lights: dict[int, Any] = {}
        self._listeners: list[Callable[[], None]] = []
        self._unsubscribe: list[CALLBACK_TYPE] = []
        # The ESPHome integration's data for the device, and the way out of
        # following it
        self._device: Any | None = None
        self._unfollow: CALLBACK_TYPE | None = None
        # Whether to wait for the bridge's delivery reports. They stop being waited
        # for when one goes missing, until the next one arrives.
        self._reports_sent = True
        # Each payload gets a number, which the bridge repeats in its report
        self._seq = 0
        # The sends waiting for a report, by queue key: (number, result)
        self._pending: dict[int, list[tuple[int, asyncio.Future[bool]]]] = {}

    @property
    def connected(self) -> bool | None:
        """Whether the ESPHome device is connected. None when that can't be told."""
        return _connected(self._hass, self.name)

    @property
    def available(self) -> bool:
        """Whether the ESPHome device offers the action and is connected."""
        return (
            self._hass.services.has_service(ESPHOME_DOMAIN, self._service)
            and self.connected is not False
        )

    @property
    def device_id(self) -> str | None:
        """The ESPHome device in the device registry, for lights to hang under."""
        if (entry := _esphome_entry(self._hass, self.name)) is None:
            return None
        devices = dr.async_entries_for_config_entry(
            dr.async_get(self._hass), entry.entry_id
        )
        # Not one of the sub-devices an ESPHome device can declare
        main = [device for device in devices if device.via_device_id is None]
        return main[0].id if main else None

    @callback
    def _check_missing(self, _: Event | None = None) -> None:
        """Keep a repair issue while no ESPHome device offers the bridge's action.

        That is a device that was renamed, removed, or flashed without the bridge.
        One that is merely offline keeps its action.
        """
        if self._entry_id is None or not self._hass.is_running:
            return
        issue_id = missing_issue_id(self._entry_id)
        if self._hass.services.has_service(ESPHOME_DOMAIN, self._service):
            ir.async_delete_issue(self._hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self._hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key="bridge_missing",
            translation_placeholders={"bridge": self.name},
        )

    @callback
    def _changed(self) -> None:
        self._follow_device()
        self._check_missing()
        for listener in list(self._listeners):
            listener()

    @callback
    def _follow_device(self) -> None:
        """Hear about the ESPHome device connecting and disconnecting."""
        device = _esphome_data(self._hass, self.name)
        if device is self._device:
            return
        self._stop_following()
        self._device = device
        subscribe = getattr(device, "async_subscribe_device_updated", None)
        if subscribe is not None:
            self._unfollow = subscribe(self._changed)

    @callback
    def _stop_following(self) -> None:
        if self._unfollow is not None:
            try:
                self._unfollow()
            except (KeyError, ValueError):
                # The ESPHome entry was unloaded, and its subscriptions with it
                pass
        self._unfollow = None
        self._device = None

    @callback
    def async_start(self) -> None:
        """Follow the device coming and going, and its delivery reports."""

        @callback
        def is_bridge_service(data: dict) -> bool:
            return (
                data[ATTR_DOMAIN] == ESPHOME_DOMAIN
                and data[ATTR_SERVICE] == self._service
            )

        @callback
        def changed(_: Event) -> None:
            self._changed()

        # The ESPHome integration registers the action each time it sets the device
        # up, so this also picks up a device that was added or reloaded later
        self._unsubscribe = [
            self._hass.bus.async_listen(event, changed, event_filter=is_bridge_service)
            for event in (EVENT_SERVICE_REGISTERED, EVENT_SERVICE_REMOVED)
        ]
        self._follow_device()
        if self._hass.is_running:
            self._check_missing()
        else:
            # The ESPHome integration may not have set its devices up yet
            self._unsubscribe.append(
                self._hass.bus.async_listen_once(
                    EVENT_HOMEASSISTANT_STARTED, self._check_missing
                )
            )

        @callback
        def sent(event: Event) -> None:
            if not self.is_from_bridge(event):
                return
            self._reports_sent = True
            self._note_protocol(_protocol(event.data))
            try:
                key = int(event.data["key"])
            except (KeyError, TypeError, ValueError):
                return
            try:
                seq = int(event.data["seq"])
            except (KeyError, TypeError, ValueError):
                seq = _MAX_SEQ
            delivered = event.data.get("result") != "dropped"
            if not delivered:
                _LOGGER.debug("%s dropped payload %s (key %s)", self.name, seq, key)

            # A payload that was replaced on the bridge before it went out has no
            # report of its own: what became of its replacement is its result too
            waiting = self._pending.pop(key, [])
            for number, result in waiting:
                if number <= seq and not result.done():
                    result.set_result(delivered)
            if later := [item for item in waiting if item[0] > seq]:
                self._pending[key] = later

        self._unsubscribe.append(self._hass.bus.async_listen(SENT_EVENT, sent))

    @callback
    def async_stop(self) -> None:
        """Stop following the device."""
        for unsubscribe in self._unsubscribe:
            unsubscribe()
        self._unsubscribe = []
        self._stop_following()

    @callback
    def async_add_listener(self, listener: Callable[[], None]) -> CALLBACK_TYPE:
        """Call listener when the bridge becomes available or unavailable."""
        self._listeners.append(listener)

        @callback
        def remove() -> None:
            self._listeners.remove(listener)

        return remove

    def is_from_bridge(self, event: Event) -> bool:
        """Whether an event came from this bridge's ESPHome device."""
        # The device reports its name with hyphens; its actions use underscores
        return str(event.data.get("device", "")).replace("-", "_") == self.name

    def diagnostics(self) -> dict[str, Any]:
        """The bridge's state, for a diagnostics download. Never the mesh key."""
        return {
            "name": self.name,
            "available": self.available,
            "connected": self.connected,
            "can_listen": self.can_listen,
            "can_describe": self._hass.services.has_service(
                ESPHOME_DOMAIN, f"{self.name}{DESCRIBE_SUFFIX}"
            ),
            "protocol": self.protocol,
            "protocol_needed": MIN_BRIDGE_PROTOCOL,
            "waits_for_reports": self._reports_sent,
            "payloads_sent": self._seq,
            "waiting_for_report": sum(len(items) for items in self._pending.values()),
        }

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
        reported = await self._async_send(
            _GROUP_ON_KEY + group_id, self._encoder.group(group_id, bytes((0xFF,)))
        )
        # The effect takes the slot of an older command for the group that is still
        # queued, which is ahead of the "on". Once the "on" has gone out there is no
        # such command left; without a report, the queue is given a moment.
        if not reported:
            await asyncio.sleep(SCENE_DELAY)
        await self._async_send(
            _GROUP_KEY + group_id,
            self._encoder.scene(group_id, flash, speed, steps),
        )

    async def async_send_light_scene(
        self, light_id: int, flash: bool, speed: int, steps: list[int]
    ) -> None:
        """Start a built-in effect on one bulb, the way it is done for a group."""
        reported = await self._async_send(
            _LIGHT_ON_KEY + light_id, self._encoder.single(light_id, bytes((0xFF,)))
        )
        if not reported:
            await asyncio.sleep(SCENE_DELAY)
        await self._async_send(
            light_id, self._encoder.light_scene(light_id, flash, speed, steps)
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
        await self._async_call(f"{self.name}{LISTEN_SUFFIX}", {"seconds": seconds})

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
            raise self._error("describe_unsupported")

        # Events can get lost on the way. The device says how many it sent, so a
        # report with some missing is asked for once more.
        for _ in range(2):
            described = parse_described(await self._async_describe(service, timeout))
            if described.protocol is not None:
                self._note_protocol(described.protocol)
            if described.complete:
                _LOGGER.debug(
                    "%s declares %d lights and %d groups",
                    self.name,
                    len(described.lights),
                    len(described.groups),
                )
                return described
            _LOGGER.debug("%s's report arrived with parts missing", self.name)
        raise self._error("describe_incomplete")

    async def _async_describe(
        self, service: str, timeout: float
    ) -> list[dict[str, Any]]:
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
            await self._async_call(service, {"request": request})
            async with asyncio.timeout(timeout):
                await done.wait()
        except TimeoutError as err:
            raise self._error("describe_timeout") from err
        finally:
            unsubscribe()
        return events

    @callback
    def _note_protocol(self, protocol: int) -> None:
        """Keep a repair issue for as long as the bridge's firmware is too old."""
        changed = protocol != self.protocol
        self.protocol = protocol
        if self._entry_id is None or not changed:
            return
        issue_id = outdated_issue_id(self._entry_id)
        if protocol >= MIN_BRIDGE_PROTOCOL:
            ir.async_delete_issue(self._hass, DOMAIN, issue_id)
            return
        _LOGGER.warning(
            "%s runs bridge firmware version %s; this integration needs %s or newer",
            self.name,
            protocol,
            MIN_BRIDGE_PROTOCOL,
        )
        ir.async_create_issue(
            self._hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key="bridge_outdated",
            translation_placeholders={
                "bridge": self.name,
                "found": str(protocol),
                "needed": str(MIN_BRIDGE_PROTOCOL),
            },
        )

    def _error(self, key: str) -> HomeAssistantError:
        return HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key=key,
            translation_placeholders={"bridge": self.name},
        )

    async def _async_send(self, key: int, payload: bytes) -> bool:
        """Hand a payload to the bridge and wait for its report that it went out.

        Returns whether there was a report. Raises if the bridge dropped the payload.
        """
        self._seq = self._seq % _MAX_SEQ + 1
        seq = self._seq
        result: asyncio.Future[bool] | None = None
        if self._reports_sent:
            result = self._hass.loop.create_future()
            self._pending.setdefault(key, []).append((seq, result))
        try:
            await self._async_call(
                self._service, {"key": key, "data": payload.hex(), "seq": seq}
            )
            if result is None:
                return False
            try:
                async with asyncio.timeout(SENT_TIMEOUT):
                    sent = await result
            except TimeoutError:
                # No report: carry on without waiting for them, until one arrives
                _LOGGER.debug(
                    "%s didn't report payload %s (key %s) within %s seconds",
                    self.name,
                    seq,
                    key,
                    SENT_TIMEOUT,
                )
                self._reports_sent = False
                return False
        finally:
            if result is not None:
                self._forget(key, result)
        if not sent:
            raise self._error("bridge_dropped")
        return True

    def _forget(self, key: int, result: asyncio.Future[bool]) -> None:
        waiting = [item for item in self._pending.get(key, []) if item[1] is not result]
        if waiting:
            self._pending[key] = waiting
        else:
            self._pending.pop(key, None)

    async def _async_call(self, service: str, data: dict[str, Any]) -> None:
        """Call one of the device's actions, with errors that name the bridge."""
        try:
            await self._hass.services.async_call(
                ESPHOME_DOMAIN, service, data, blocking=True
            )
        except vol.Invalid as err:
            # The action takes other arguments: the device runs another version
            _LOGGER.debug("%s refused the arguments of %s: %s", self.name, service, err)
            self._note_protocol(0)
            raise self._error("bridge_outdated") from err
        except HomeAssistantError as err:
            # ServiceNotFound for a device that was removed, the ESPHome
            # integration's own error for one that is offline
            if not isinstance(err, ServiceNotFound):
                _LOGGER.debug("%s could not be called: %s", service, err)
            raise self._error("bridge_unavailable") from err
