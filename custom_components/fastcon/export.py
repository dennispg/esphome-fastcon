"""Read what the brMesh phone app exports: the mesh key, the bulbs and the groups.

Three things can be read:

- The app's backup file (from "Export"): base64 text of AES-encrypted JSON with the
  mesh key (Ctrlkey), the devices (BleDv) and the groups (Group).
- The text in the app's "Share" QR code: the same encryption around
  "<json array of devices>;<mesh key>".
- The app's shared_prefs/setting.xml, which only holds the mesh key.

The formats, and the key the app encrypts with, were worked out from the app by
Zoft123 for ha-esp-ble-bridge (rootfs/app/brmesh_export.py). The key is the same in
every copy of the app, so the encryption keeps nothing secret.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .bridge import Described
from .const import (
    CONF_EFFECTS,
    CONF_GROUP_ID,
    CONF_KIND,
    CONF_LIGHT_ID,
    CONF_MEMBERS,
    DEVICE_TYPE_KINDS,
    KIND_RGB_CCT,
    NON_LIGHT_DEVICE_TYPES,
)

_LOGGER = logging.getLogger(__name__)

_AES_KEY = b"brgdbrgdbrgdbrgd"
_AES_IV = b"0392039203920300"

# The Share QR code gives a bulb's type as an index into this list
_SHARE_DEVICE_TYPES = (43050, 43169, 43168, 43051, 43049, 44601)

# More than any real export, and little enough to read in one go
MAX_EXPORT_SIZE = 1_000_000


class ExportError(ValueError):
    """The text is not something the app exported. The message says why."""


@dataclass
class AppExport:
    """What an export holds, as config entry and subentry data."""

    # 8 hex characters, or None if the export has no usable key
    mesh_key: str | None = None
    described: Described = field(default_factory=Described)
    # One line for each device or group that was left out, saying why
    skipped: list[str] = field(default_factory=list)


def parse_export(text: str) -> AppExport:
    """Read any of the supported exports. Raises ExportError if it can't be read.

    Slow for a large text that isn't an export, so not for the event loop.
    """
    try:
        export = _parse_export(text)
    except ExportError as err:
        _LOGGER.debug("The export can't be used: %s", err)
        raise
    except (ArithmeticError, LookupError, RecursionError, TypeError, ValueError) as err:
        # Something in it has another shape than the app writes
        _LOGGER.debug("The export can't be read", exc_info=True)
        raise ExportError("its contents are not what the app writes") from err
    _LOGGER.debug(
        "The export holds %d lights and %d groups, %s a mesh key; left out: %s",
        len(export.described.lights),
        len(export.described.groups),
        "with" if export.mesh_key else "without",
        export.skipped or "nothing",
    )
    return export


def _parse_export(text: str) -> AppExport:
    text = text.lstrip("﻿").strip()
    if not text:
        raise ExportError("it is empty")
    if len(text) > MAX_EXPORT_SIZE:
        raise ExportError("it is too large")

    if text.startswith("<"):
        export = _from_settings(text)
    else:
        if not text.startswith(("{", "[")):
            text = _decrypt(text)
        if text.lstrip().startswith("["):
            export = _from_share(text)
        else:
            try:
                data = json.loads(text)
            except ValueError as err:
                raise ExportError("its contents are not JSON") from err
            if not isinstance(data, dict):
                raise ExportError("its contents are not a brMesh backup")
            export = _from_backup(data)

    if export.mesh_key is None and not export.described.lights:
        raise ExportError("it holds no mesh key and no lights")
    return export


def _decrypt(text: str) -> str:
    try:
        raw = base64.b64decode(re.sub(r"\s+", "", text), validate=True)
    except (binascii.Error, ValueError) as err:
        raise ExportError("it is not a brMesh export") from err
    if not raw or len(raw) % 16:
        raise ExportError("it is not a brMesh export")

    decryptor = Cipher(algorithms.AES(_AES_KEY), modes.CBC(_AES_IV)).decryptor()
    padded = decryptor.update(raw) + decryptor.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    try:
        return (unpadder.update(padded) + unpadder.finalize()).decode("utf-8")
    except ValueError as err:
        raise ExportError("it could not be decrypted") from err


def _mesh_key(value: Any) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{8}", value.strip()):
        return value.strip().lower()
    return None


def _number(value: Any) -> int | None:
    try:
        return int(value)
    except (OverflowError, TypeError, ValueError):
        # Not a number, or one that isn't whole (JSON allows Infinity)
        return None


def _dicts(value: Any) -> list[dict[str, Any]]:
    """The entries of one of the backup's lists. Anything else holds none."""
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _add_light(
    export: AppExport, taken: set[int], address: Any, name: Any, device_type: Any
) -> int | None:
    """Add one device as a light, or note why not. Returns its light id if added."""
    light_id = _number(address)
    device_type = _number(device_type)
    title = str(name).strip() if name else ""
    shown = title or f"device {light_id}"
    if device_type in NON_LIGHT_DEVICE_TYPES:
        export.skipped.append(f"{shown}: not a light")
    elif light_id is None or light_id < 1:
        export.skipped.append(f"{shown}: no light ID")
    elif light_id > 255:
        export.skipped.append(f"{shown}: light ID {light_id} is above 255")
    elif light_id in taken:
        export.skipped.append(f"{shown}: light ID {light_id} is used twice")
    else:
        taken.add(light_id)
        export.described.lights.append(
            (
                title or f"Light {light_id}",
                {
                    CONF_LIGHT_ID: light_id,
                    # A type that isn't known is taken to be the most capable kind
                    CONF_KIND: DEVICE_TYPE_KINDS.get(device_type, KIND_RGB_CCT),
                },
            )
        )
        return light_id
    return None


def _from_backup(data: dict[str, Any]) -> AppExport:
    export = AppExport(mesh_key=_mesh_key(data.get("Ctrlkey")))
    # The app's exports don't hold the effects, which are the bridge's or made here
    export.described.has_effects = False

    devices = _dicts(data.get("BleDv"))
    # In the order the app shows them
    devices.sort(
        key=lambda device: (
            _number(device.get("index")) is None,
            _number(device.get("index")) or 0,
            _number(device.get("addr")) or 0,
        )
    )
    taken: set[int] = set()
    # Each light's group number as the app stored it in the bulb
    light_groups: dict[int, int | None] = {}
    for device in devices:
        light_id = _add_light(
            export, taken, device.get("addr"), device.get("name"), device.get("type")
        )
        if light_id is not None:
            light_groups[light_id] = _number(device.get("groupId"))

    kinds = {
        data[CONF_LIGHT_ID]: data[CONF_KIND] for _, data in export.described.lights
    }
    seen: set[int] = set()
    for group in _dicts(data.get("Group")):
        group_id = _number(group.get("groupId"))
        name = str(group.get("groupName") or "").strip()
        if group_id is None or not 0 <= group_id <= 255 or group_id in seen:
            export.skipped.append(f"{name or 'a group'}: no usable group ID")
            continue
        # Group 0 is every bulb
        members = sorted(
            light_id
            for light_id, light_group in light_groups.items()
            if group_id in (0, light_group)
        )
        if not members:
            export.skipped.append(f"{name or f'group {group_id}'}: no lights in it")
            continue
        seen.add(group_id)
        member_kinds = {kinds[member] for member in members}
        export.described.groups.append(
            (
                name or ("All" if group_id == 0 else f"Group {group_id}"),
                {
                    CONF_GROUP_ID: group_id,
                    # A mixed group is offered everything
                    CONF_KIND: member_kinds.pop()
                    if len(member_kinds) == 1
                    else KIND_RGB_CCT,
                    CONF_MEMBERS: members,
                    CONF_EFFECTS: [],
                },
            )
        )

    # The app keeps a second mesh, with its own key, for lamps with a radar sensor
    radar = _dicts(data.get("Radar_Dv"))
    if radar:
        export.skipped.append(
            f"{len(radar)} radar lights: they are in a separate mesh with its own key"
        )
    return export


def _from_share(text: str) -> AppExport:
    array_text, _, key = text.rpartition(";")
    try:
        devices = json.loads(array_text)
    except ValueError as err:
        raise ExportError("its contents are not a brMesh share code") from err
    if not isinstance(devices, list):
        raise ExportError("its contents are not a brMesh share code")

    export = AppExport(mesh_key=_mesh_key(key))
    taken: set[int] = set()
    for device in devices:
        if not isinstance(device, dict):
            continue
        index = _number(device.get("t"))
        device_type = (
            _SHARE_DEVICE_TYPES[index]
            if index is not None and 0 <= index < len(_SHARE_DEVICE_TYPES)
            else None
        )
        _add_light(export, taken, device.get("a"), device.get("n"), device_type)
    return export


def _from_settings(text: str) -> AppExport:
    # Only one value is wanted, so the XML isn't parsed as such
    # Bounded, so text that only looks like it doesn't take long to give up on
    match = re.search(r'name="ctrlKey"[^<>]{0,200}>\s{0,200}([0-9a-fA-F]{8})\s*<', text)
    if match is None:
        raise ExportError("it holds no mesh key")
    return AppExport(mesh_key=match.group(1).lower())
