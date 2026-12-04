"""Bringing bulbs that have been reset into this mesh.

See the pairing notes in protocol.py for the exchange. For a while, this asks bulbs
to identify themselves, gives each reset one that answers the next free light id and
the mesh key, and waits for its first heartbeat as confirmation.

Bulbs that are in a mesh answer the scan too. They are left alone: the ones in this
mesh already have a light id, and the others are somebody else's.

A light id is free when no light in Home Assistant has it, no bulb paired earlier was
given it, and no bulb of this mesh is heard using it. The last one covers bulbs that
were paired in the app and never added here, so nothing is handed out until the mesh
has been listened to for a moment.

A search can also be for one bulb that takes the place of an existing light: the
bulb is then given that light's id.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from homeassistant.core import Event, HomeAssistant, callback

from .bridge import FastconBridge
from .const import ADVERTISEMENT_EVENT, DEVICE_TYPE_KINDS, KIND_RGB_CCT
from .protocol import BulbIdentity, decode_identity

_LOGGER = logging.getLogger(__name__)

# How long to look for bulbs, and how often to send something
DURATION = 30
INTERVAL = 1.0
# How long the mesh is listened to before the first bulb is given a light id
SETTLE = 4.0
# How long to keep listening for the answer of a bulb that was given its id last
GRACE = 2.0
# How many times a bulb is given its id and key before giving up on an answer
MAX_ASSIGNS = 8
MAX_LIGHT_ID = 255


@dataclass
class FoundBulb:
    """A reset bulb that answered the scan."""

    identity: BulbIdentity
    light_id: int
    mac: str
    # Whether a heartbeat with its light id and our key was heard
    confirmed: bool = False
    assigns: int = 0

    @property
    def kind(self) -> str:
        """The bulb type for the device type it announced."""
        return DEVICE_TYPE_KINDS.get(self.identity.device_type, KIND_RGB_CCT)

    @property
    def kind_known(self) -> bool:
        return self.identity.device_type in DEVICE_TYPE_KINDS


class PairingSession:
    """One search for new bulbs, or for the one bulb that replaces a light."""

    def __init__(
        self,
        hass: HomeAssistant,
        bridge: FastconBridge,
        taken_light_ids: set[int],
        replace_light_id: int | None = None,
    ) -> None:
        self._hass = hass
        self._bridge = bridge
        self._taken = set(taken_light_ids)
        self._replace = replace_light_id
        self._duration = DURATION
        self._interval = INTERVAL
        self._settle = min(SETTLE, DURATION / 2)
        self._grace = GRACE
        self._bulbs: dict[bytes, FoundBulb] = {}
        # Device ids of bulbs heard that belong to another mesh
        self._other_mesh: set[bytes] = set()
        # When replacing: whether a bulb of this mesh still answers to the light's id
        self.old_bulb_heard = False

    @property
    def other_mesh_count(self) -> int:
        """How many bulbs answered that are in some other mesh."""
        return len(self._other_mesh)

    @property
    def found_count(self) -> int:
        """How many reset bulbs answered, given a light id or not."""
        return len(self._bulbs)

    def _next_light_id(self) -> int | None:
        for light_id in range(1, MAX_LIGHT_ID + 1):
            if light_id not in self._taken:
                return light_id
        return None

    @callback
    def _heard(self, event: Event) -> None:
        # Another bridge may be listening too, to bulbs this one doesn't reach
        if not self._bridge.is_from_bridge(event):
            return
        try:
            frame = bytes.fromhex(event.data["data"])
        except (KeyError, TypeError, ValueError):
            return

        if (identity := decode_identity(frame)) is not None:
            if identity.device_id in self._bulbs:
                return
            if not identity.is_unpaired:
                if identity.key != self._bridge.mesh_key:
                    self._other_mesh.add(identity.device_id)
                return
            light_id = self._replace or self._next_light_id()
            if light_id is None:
                return
            self._taken.add(light_id)
            mac = str(event.data.get("mac", ""))
            _LOGGER.debug(
                "Reset bulb %s (%s, type %s) answered; light ID %s is kept for it",
                identity.device_id.hex(),
                mac,
                identity.device_type,
                light_id,
            )
            self._bulbs[identity.device_id] = FoundBulb(identity, light_id, mac)
            return

        if (light_id := self._bridge.heartbeat(frame)) is not None:
            self._heard_in_mesh(light_id)

    @callback
    def _heard_in_mesh(self, light_id: int) -> None:
        """A bulb of this mesh said it has this light id."""
        holders = [bulb for bulb in self._bulbs.values() if bulb.light_id == light_id]
        if any(bulb.assigns for bulb in holders):
            # After the id was given out, this is the answer that was waited for
            for bulb in holders:
                if bulb.assigns and not bulb.confirmed:
                    _LOGGER.debug("Light ID %s answered with this mesh's key", light_id)
                    bulb.confirmed = True
            return

        # Before that, it is some other bulb's: one that isn't in Home Assistant
        if light_id not in self._taken or holders:
            _LOGGER.debug("Light ID %s is in use in the mesh already", light_id)
        self._taken.add(light_id)
        if self._replace is not None:
            if light_id == self._replace:
                self.old_bulb_heard = True
            return
        for bulb in holders:
            if (free := self._next_light_id()) is None:
                del self._bulbs[bulb.identity.device_id]
                continue
            self._taken.add(free)
            bulb.light_id = free

    def _next_to_assign(self) -> FoundBulb | None:
        if self._replace is not None and (self.old_bulb_heard or len(self._bulbs) != 1):
            # Which bulb is meant can't be told, or the light's id isn't free
            return None
        waiting = [
            bulb
            for bulb in self._bulbs.values()
            if not bulb.confirmed and bulb.assigns < MAX_ASSIGNS
        ]
        # The one that has been asked the fewest times
        return min(waiting, key=lambda bulb: bulb.assigns, default=None)

    def _waiting_for_answer(self) -> bool:
        return any(bulb.assigns and not bulb.confirmed for bulb in self._bulbs.values())

    async def async_run(self) -> list[FoundBulb]:
        """Search, and return the bulbs that were given a light id, by light id."""
        unsubscribe = self._hass.bus.async_listen(ADVERTISEMENT_EVENT, self._heard)
        try:
            await self._bridge.async_listen(max(1, round(self._duration + self._grace)))
            loop = asyncio.get_running_loop()
            started = loop.time()
            deadline = started + self._duration
            scan_next = True
            while loop.time() < deadline:
                settled = loop.time() >= started + self._settle
                bulb = None if scan_next or not settled else self._next_to_assign()
                if bulb is None:
                    # Keeps bulbs answering, and finds ones switched on late
                    await self._bridge.async_send_pairing_scan()
                else:
                    bulb.assigns += 1
                    _LOGGER.debug(
                        "Giving bulb %s light ID %s (attempt %s)",
                        bulb.identity.device_id.hex(),
                        bulb.light_id,
                        bulb.assigns,
                    )
                    await self._bridge.async_send_pairing_assign(
                        bulb.identity, bulb.light_id
                    )
                scan_next = not scan_next
                await asyncio.sleep(self._interval)
                if self._replace is not None and any(
                    bulb.confirmed for bulb in self._bulbs.values()
                ):
                    break

            # The bulb that was given its id last hasn't had time to answer
            grace_ends = loop.time() + self._grace
            while self._waiting_for_answer() and loop.time() < grace_ends:
                await asyncio.sleep(min(self._interval, 0.1))
        finally:
            unsubscribe()

        paired = sorted(
            (bulb for bulb in self._bulbs.values() if bulb.assigns),
            key=lambda bulb: bulb.light_id,
        )
        _LOGGER.debug(
            "Search over: %d reset bulbs answered, %d were given a light ID, "
            "%d of those answered with this mesh's key, %d belong to another mesh",
            len(self._bulbs),
            len(paired),
            sum(bulb.confirmed for bulb in paired),
            len(self._other_mesh),
        )
        return paired
