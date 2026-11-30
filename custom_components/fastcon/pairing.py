"""Bringing bulbs that belong to no mesh into this one.

See the pairing notes in protocol.py for the exchange. For a while, this asks such
bulbs to identify themselves, gives each one that answers the next free light id and
the mesh key, and waits for its first heartbeat as confirmation.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from homeassistant.core import Event, HomeAssistant, callback

from .bridge import FastconBridge
from .const import ADVERTISEMENT_EVENT
from .protocol import decode_identity

# How long to look for bulbs, and how often to send something
DURATION = 30
INTERVAL = 1.0
# How many times a bulb is given its id and key before giving up on an answer
MAX_ASSIGNS = 8
MAX_LIGHT_ID = 255


@dataclass
class FoundBulb:
    """A bulb that answered the scan."""

    identity: bytes
    light_id: int
    mac: str
    # Whether a heartbeat with its light id and our key was heard
    confirmed: bool = False
    assigns: int = 0


class PairingSession:
    """One search for new bulbs."""

    def __init__(
        self,
        hass: HomeAssistant,
        bridge: FastconBridge,
        taken_light_ids: set[int],
    ) -> None:
        self._hass = hass
        self._bridge = bridge
        self._taken = set(taken_light_ids)
        self._duration = DURATION
        self._interval = INTERVAL
        self._bulbs: dict[bytes, FoundBulb] = {}

    def _next_light_id(self) -> int | None:
        for light_id in range(1, MAX_LIGHT_ID + 1):
            if light_id not in self._taken:
                return light_id
        return None

    @callback
    def _heard(self, event: Event) -> None:
        try:
            frame = bytes.fromhex(event.data["data"])
        except (KeyError, TypeError, ValueError):
            return

        if (identity := decode_identity(frame)) is not None:
            if identity in self._bulbs:
                return
            if (light_id := self._next_light_id()) is None:
                return
            self._taken.add(light_id)
            self._bulbs[identity] = FoundBulb(
                identity, light_id, str(event.data.get("mac", ""))
            )
            return

        if (light_id := self._bridge.heartbeat(frame)) is not None:
            for bulb in self._bulbs.values():
                if bulb.light_id == light_id:
                    bulb.confirmed = True

    def _next_to_assign(self) -> FoundBulb | None:
        waiting = [
            bulb
            for bulb in self._bulbs.values()
            if not bulb.confirmed and bulb.assigns < MAX_ASSIGNS
        ]
        # The one that has been asked the fewest times
        return min(waiting, key=lambda bulb: bulb.assigns, default=None)

    async def async_run(self) -> list[FoundBulb]:
        """Search for the whole duration and return the bulbs found, by light id."""
        unsubscribe = self._hass.bus.async_listen(ADVERTISEMENT_EVENT, self._heard)
        try:
            await self._bridge.async_listen(max(1, round(self._duration)))
            loop = asyncio.get_running_loop()
            deadline = loop.time() + self._duration
            scan_next = True
            while loop.time() < deadline:
                bulb = None if scan_next else self._next_to_assign()
                if bulb is None:
                    # Keeps bulbs answering, and finds ones switched on late
                    await self._bridge.async_send_pairing_scan()
                else:
                    bulb.assigns += 1
                    await self._bridge.async_send_pairing_assign(
                        bulb.identity, bulb.light_id
                    )
                scan_next = not scan_next
                await asyncio.sleep(self._interval)
        finally:
            unsubscribe()
        return sorted(self._bulbs.values(), key=lambda bulb: bulb.light_id)
