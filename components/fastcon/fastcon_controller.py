import esphome.codegen as cg
import esphome.config_validation as cv
import esphome.final_validate as fv
from esphome import automation
from esphome.components import esp32_ble, esp32_ble_tracker, light
from esphome.const import CONF_CONTINUOUS, CONF_ID, CONF_LIGHT_ID
from esphome.core import CORE

DEPENDENCIES = ["esp32_ble"]
# The controller's C++ uses the light headers even when no lights are declared
# (a bridge-only controller)
AUTO_LOAD = ["light"]

CONF_MESH_KEY = "mesh_key"
CONF_ADV_INTERVAL_MIN = "adv_interval_min"
CONF_ADV_INTERVAL_MAX = "adv_interval_max"
CONF_ADV_DURATION = "adv_duration"
CONF_ADV_GAP = "adv_gap"
CONF_MAX_QUEUE_SIZE = "max_queue_size"
CONF_REPEAT_COUNT = "repeat_count"
CONF_GROUP_ID = "group_id"
CONF_GROUP = "group"
CONF_TX_POWER = "tx_power"
CONF_BRIDGE = "bridge"

esp_power_level_t = cg.global_ns.enum("esp_power_level_t")
# Advertising TX power in dBm
TX_POWER_LEVELS = {
    -12: esp_power_level_t.ESP_PWR_LVL_N12,
    -9: esp_power_level_t.ESP_PWR_LVL_N9,
    -6: esp_power_level_t.ESP_PWR_LVL_N6,
    -3: esp_power_level_t.ESP_PWR_LVL_N3,
    0: esp_power_level_t.ESP_PWR_LVL_N0,
    3: esp_power_level_t.ESP_PWR_LVL_P3,
    6: esp_power_level_t.ESP_PWR_LVL_P6,
    9: esp_power_level_t.ESP_PWR_LVL_P9,
}

DEFAULT_ADV_INTERVAL_MIN = 0x20
DEFAULT_ADV_INTERVAL_MAX = 0x40
DEFAULT_ADV_DURATION = 50
DEFAULT_ADV_GAP = 10
DEFAULT_MAX_QUEUE_SIZE = 100
DEFAULT_REPEAT_COUNT = 1


def validate_hex_bytes(value):
    # Returns the key as a normalised 8-character hex string (not a number), so that
    # cv.sensitive can mask it: it only masks string values.
    if isinstance(value, str):
        value = value.replace(" ", "")
        if len(value) != 8 or any(
            char not in "0123456789abcdefABCDEF" for char in value
        ):
            raise cv.Invalid("Mesh key must be exactly 8 hex digits (4 bytes)")
        return value.lower()
    raise cv.Invalid("Mesh key must be a string")


# Marks the mesh key as a secret so config dumps and frontends mask it. cv.sensitive is
# new in ESPHome 2026.x; older versions don't have it and get the plain validator.
_sensitive = getattr(cv, "sensitive", lambda inner: inner)


fastcon_ns = cg.esphome_ns.namespace("fastcon")
FastconController = fastcon_ns.class_("FastconController", cg.Component)
SetGroupAction = fastcon_ns.class_(
    "SetGroupAction", automation.Action, cg.Parented.template(FastconController)
)
AssignMembersAction = fastcon_ns.class_(
    "AssignMembersAction", automation.Action, cg.Parented.template(FastconController)
)


def validate_queue_size(config):
    if config[CONF_MAX_QUEUE_SIZE] < 2:
        raise cv.Invalid("max_queue_size must be at least 2 for the two-packet group scene operation")
    return config


def _validate_key_or_bridge(config):
    if CONF_MESH_KEY not in config and not config[CONF_BRIDGE]:
        raise cv.Invalid(
            "mesh_key is required. It can only be left out with bridge: true, "
            "when Home Assistant builds the commands and no lights are declared here"
        )
    return config


ACTIONS_NEEDING_KEY = ("fastcon.set_group", "fastcon.assign_members")


def _find_actions(node, names):
    """Yield (name, config) for each of the named actions anywhere in a validated config."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key in names:
                yield key, value
            yield from _find_actions(value, names)
    elif isinstance(node, list):
        for item in node:
            yield from _find_actions(item, names)


def _final_validate(config):
    # A bridge-only controller has no mesh key, and these actions encrypt with it
    if CONF_MESH_KEY not in config:
        for name, action in _find_actions(fv.full_config.get(), ACTIONS_NEEDING_KEY):
            if not isinstance(action, dict) or action.get(CONF_ID) == config[CONF_ID]:
                raise cv.Invalid(
                    f"{name} needs a mesh_key on its fastcon controller. A controller "
                    "without one (bridge: true) only sends what Home Assistant gives it"
                )
    # The bridge's action is registered from C++, which the api component only
    # compiles in when asked to
    if config[CONF_BRIDGE]:
        api_config = fv.full_config.get().get("api")
        if api_config is None or not api_config.get("custom_services"):
            raise cv.Invalid(
                "bridge: true needs the native API with custom services. "
                "Add 'custom_services: true' under 'api:'",
                [CONF_BRIDGE],
            )
    return config


FINAL_VALIDATE_SCHEMA = _final_validate

CONFIG_SCHEMA = cv.All(
    cv.Schema(
        {
            cv.Optional(CONF_ID, default="fastcon_controller"): cv.declare_id(
                FastconController
            ),
            cv.GenerateID(esp32_ble.CONF_BLE_ID): cv.use_id(esp32_ble.ESP32BLE),
            # Required unless this is only a radio bridge (see _validate_key_or_bridge)
            cv.Optional(CONF_MESH_KEY): _sensitive(validate_hex_bytes),
            # Adds the fastcon_send_raw API action, so Home Assistant can send
            # ready-made payloads through this controller's queue
            cv.Optional(CONF_BRIDGE, default=False): cv.boolean,
            # Advertising TX power in dBm. Left at the Bluetooth stack's default unless set.
            cv.Optional(CONF_TX_POWER): cv.enum(TX_POWER_LEVELS, int=True),
            cv.Optional(
                CONF_ADV_INTERVAL_MIN, default=DEFAULT_ADV_INTERVAL_MIN
            ): cv.uint16_t,
            cv.Optional(
                CONF_ADV_INTERVAL_MAX, default=DEFAULT_ADV_INTERVAL_MAX
            ): cv.uint16_t,
            cv.Optional(CONF_ADV_DURATION, default=DEFAULT_ADV_DURATION): cv.uint16_t,
            cv.Optional(CONF_ADV_GAP, default=DEFAULT_ADV_GAP): cv.uint16_t,
            cv.Optional(
                CONF_MAX_QUEUE_SIZE, default=DEFAULT_MAX_QUEUE_SIZE
            ): cv.positive_int,
            # Broadcast each command this many times, interleaved across lights
            cv.Optional(CONF_REPEAT_COUNT, default=DEFAULT_REPEAT_COUNT): cv.int_range(
                min=1, max=5
            ),
        }
    ).extend(cv.COMPONENT_SCHEMA),
    _validate_key_or_bridge,
    validate_queue_size,
)


async def to_code(config):
    var = cg.new_Pvariable(config[CONF_ID])
    await cg.register_component(var, config)

    # Get the Bluetooth controller's advertising start/stop results, which arrive
    # asynchronously, so a rejected advertisement shows up in the logs
    ble = await cg.get_variable(config[esp32_ble.CONF_BLE_ID])
    esp32_ble.register_gap_event_handler(ble, var)

    if CONF_TX_POWER in config:
        cg.add(var.set_tx_power(config[CONF_TX_POWER]))

    if CONF_MESH_KEY in config:
        mesh_key = int(str(config[CONF_MESH_KEY]), 16)
        key_bytes = [(mesh_key >> (i * 8)) & 0xFF for i in range(3, -1, -1)]
        cg.add(var.set_mesh_key(key_bytes))

    if config[CONF_BRIDGE]:
        cg.add_define("USE_FASTCON_BRIDGE")

        # With a tracker in the config the bridge can also listen: the fastcon_listen
        # action opens a window, and what is heard goes to Home Assistant as events
        tracker_config = CORE.config.get("esp32_ble_tracker")
        if tracker_config is not None:
            cg.add_define("USE_FASTCON_BRIDGE_RX")
            # Events to Home Assistant, without asking for homeassistant_services: true
            cg.add_define("USE_API_HOMEASSISTANT_SERVICES")
            await esp32_ble_tracker.register_ble_device(
                var, {esp32_ble_tracker.CONF_ESP32_BLE_ID: tracker_config[CONF_ID]}
            )
            # A tracker that scans continuously is left to it. Otherwise the listen
            # window starts and stops its own scan.
            continuous = tracker_config["scan_parameters"][CONF_CONTINUOUS]
            cg.add(var.set_listen_manages_scan(not continuous))

    if config[CONF_ADV_INTERVAL_MAX] < config[CONF_ADV_INTERVAL_MIN]:
        raise cv.Invalid(
            f"adv_interval_max ({config[CONF_ADV_INTERVAL_MAX]}) must be >= "
            f"adv_interval_min ({config[CONF_ADV_INTERVAL_MIN]})"
        )

    cg.add(var.set_adv_interval_min(config[CONF_ADV_INTERVAL_MIN]))
    cg.add(var.set_adv_interval_max(config[CONF_ADV_INTERVAL_MAX]))
    cg.add(var.set_adv_duration(config[CONF_ADV_DURATION]))
    cg.add(var.set_adv_gap(config[CONF_ADV_GAP]))
    cg.add(var.set_max_queue_size(config[CONF_MAX_QUEUE_SIZE]))
    cg.add(var.set_repeat_count(config[CONF_REPEAT_COUNT]))


# Write a group number into one bulb. The bulb keeps it; group 0 removes it from its group.
@automation.register_action(
    "fastcon.set_group",
    SetGroupAction,
    cv.Schema(
        {
            cv.GenerateID(): cv.use_id(FastconController),
            cv.Required(CONF_LIGHT_ID): cv.templatable(cv.int_range(min=1, max=255)),
            cv.Required(CONF_GROUP_ID): cv.templatable(cv.int_range(min=0, max=255)),
        }
    ),
    synchronous=True,
)
async def set_group_to_code(config, action_id, template_arg, args):
    var = cg.new_Pvariable(action_id, template_arg)
    await cg.register_parented(var, config[CONF_ID])
    light_id = await cg.templatable(config[CONF_LIGHT_ID], args, cg.uint8)
    cg.add(var.set_light_id(light_id))
    group_id = await cg.templatable(config[CONF_GROUP_ID], args, cg.uint8)
    cg.add(var.set_group_id(group_id))
    return var


ASSIGN_MEMBERS_SCHEMA = cv.Schema(
    {
        cv.GenerateID(): cv.use_id(FastconController),
        # Omitted: every group light that has members
        cv.Optional(CONF_GROUP): cv.use_id(light.LightState),
    }
)


def _validate_assign_members(value):
    # `- fastcon.assign_members` (all groups) reaches here as {}, and
    # `- fastcon.assign_members: some_group` as the bare id
    if isinstance(value, dict):
        return ASSIGN_MEMBERS_SCHEMA(value)
    return ASSIGN_MEMBERS_SCHEMA({CONF_GROUP: value})


# Write a group light's number into each bulb listed in its members, or do that for
# every group light with members when no group is given.
@automation.register_action(
    "fastcon.assign_members",
    AssignMembersAction,
    _validate_assign_members,
    synchronous=True,
)
async def assign_members_to_code(config, action_id, template_arg, args):
    var = cg.new_Pvariable(action_id, template_arg)
    await cg.register_parented(var, config[CONF_ID])
    if CONF_GROUP in config:
        group = await cg.get_variable(config[CONF_GROUP])
        cg.add(var.set_group(group))
    return var
