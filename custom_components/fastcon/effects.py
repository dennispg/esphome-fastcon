"""The bulbs' built-in effects, as a group's list of them.

An effect is written the way the ESPHome component's fastcon_scene is:

    - name: Red Flash
      mode: flash        # or fade (the default)
      speed: 60          # 1-100, higher is faster (default 50)
      steps: [red, "off"]
"""

from __future__ import annotations

from typing import Any

from .protocol import (
    SCENE_BLUE,
    SCENE_COLD_WHITE,
    SCENE_GREEN,
    SCENE_MAX_STEP,
    SCENE_MAX_STEPS,
    SCENE_RED,
    SCENE_WARM_WHITE,
)

MODE_FADE = "fade"
MODE_FLASH = "flash"
DEFAULT_SPEED = 50

STEP_NAMES = {
    "off": 0x00,
    "blue": SCENE_BLUE,
    "red": SCENE_RED,
    "green": SCENE_GREEN,
    "yellow": SCENE_RED | SCENE_GREEN,
    "cyan": SCENE_GREEN | SCENE_BLUE,
    "magenta": SCENE_RED | SCENE_BLUE,
    "purple": SCENE_RED | SCENE_BLUE,
    "white": SCENE_RED | SCENE_GREEN | SCENE_BLUE,
    "warm_white": SCENE_WARM_WHITE,
    "cold_white": SCENE_COLD_WHITE,
}

# Offered when a group is added, as a starting point and to show the format
EXAMPLE_EFFECTS: list[dict[str, Any]] = [
    {
        "name": "Rainbow Fade",
        "mode": MODE_FADE,
        "speed": DEFAULT_SPEED,
        "steps": ["red", "yellow", "green", "cyan", "blue", "magenta"],
    },
    {
        "name": "Rainbow Flash",
        "mode": MODE_FLASH,
        "speed": DEFAULT_SPEED,
        "steps": ["red", "yellow", "green", "cyan", "blue", "magenta"],
    },
]


def _step(value: Any) -> int:
    # YAML reads an unquoted `off` as false
    if value is False:
        return 0x00
    if isinstance(value, int) and not isinstance(value, bool):
        if 0 <= value <= SCENE_MAX_STEP:
            return value
    elif isinstance(value, str):
        name = value.strip().lower().replace(" ", "_").replace("-", "_")
        if name in STEP_NAMES:
            return STEP_NAMES[name]
    raise ValueError(f"unknown step {value!r}")


def normalize_effects(value: Any) -> list[dict[str, Any]]:
    """Check a list of effects and return it in stored form (steps as numbers).

    Raises ValueError with a message that says which effect is wrong.
    """
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("write the effects as a list")

    effects: list[dict[str, Any]] = []
    names: set[str] = set()
    for index, item in enumerate(value, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"effect {index} needs a name and steps")
        name = str(item.get("name") or "").strip()
        if not name:
            raise ValueError(f"effect {index} needs a name")
        if name.lower() == "off" or name in names:
            raise ValueError(f"effect {index}: the name {name!r} is already taken")
        names.add(name)

        mode = str(item.get("mode", MODE_FADE)).strip().lower()
        if mode not in (MODE_FADE, MODE_FLASH):
            raise ValueError(f"{name}: mode is flash or fade")

        speed = item.get("speed", DEFAULT_SPEED)
        if (
            isinstance(speed, bool)
            or not isinstance(speed, int)
            or not 1 <= speed <= 100
        ):
            raise ValueError(f"{name}: speed is a whole number from 1 to 100")

        steps = item.get("steps")
        if not isinstance(steps, list) or not 1 <= len(steps) <= SCENE_MAX_STEPS:
            raise ValueError(f"{name}: an effect has 1 to {SCENE_MAX_STEPS} steps")
        try:
            numbers = [_step(step) for step in steps]
        except ValueError as err:
            raise ValueError(f"{name}: {err}") from err

        effects.append({"name": name, "mode": mode, "speed": speed, "steps": numbers})
    return effects


def describe_effects(effects: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Stored effects with their steps as names again, for showing in a form."""
    names = {number: name for name, number in reversed(STEP_NAMES.items())}
    return [
        {**effect, "steps": [names.get(step, step) for step in effect["steps"]]}
        for effect in effects
    ]
