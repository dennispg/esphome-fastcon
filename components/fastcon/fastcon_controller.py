import esphome.codegen as cg
import esphome.config_validation as cv
import esphome.final_validate as fv
from esphome import automation
from esphome.components import button, esp32_ble, esp32_ble_tracker, light, text_sensor
from esphome.const import (
    CONF_DISABLED_BY_DEFAULT,
    CONF_ENTITY_CATEGORY,
    CONF_ID,
    CONF_ICON,
    CONF_LIGHT_ID,
    CONF_NAME,
    ENTITY_CATEGORY_CONFIG,
    ENTITY_CATEGORY_DIAGNOSTIC,
)
from esphome.core import CORE

DEPENDENCIES = ["esp32_ble"]


def auto_load(config):
    # The pairing-state entities only exist in discovery (mesh_key: auto) builds;
    # loading their components gives the firmware the C++ headers and symbols.
    if config.get(CONF_MESH_KEY) == "auto":
        return ["button", "text_sensor"]
    return []


AUTO_LOAD = auto_load

CONF_MESH_KEY = "mesh_key"
CONF_DISCOVERY = "discovery"
CONF_MAX_LIGHTS = "max_lights"
CONF_SCAN_TIMEOUT_S = "scan_timeout_s"
CONF_EXIT_ON_STATE = "exit_on_state"
CONF_ADV_INTERVAL_MIN = "adv_interval_min"
CONF_ADV_INTERVAL_MAX = "adv_interval_max"
CONF_ADV_DURATION = "adv_duration"
CONF_ADV_GAP = "adv_gap"
CONF_MAX_QUEUE_SIZE = "max_queue_size"
CONF_REPEAT_COUNT = "repeat_count"
CONF_GROUP_ID = "group_id"
CONF_GROUP = "group"
CONF_TX_POWER = "tx_power"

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
SetMeshKeyAction = fastcon_ns.class_(
    "SetMeshKeyAction", automation.Action, cg.Parented.template(FastconController)
)
AssignMembersAction = fastcon_ns.class_(
    "AssignMembersAction", automation.Action, cg.Parented.template(FastconController)
)
# Operational entities, created automatically in discovery (mesh_key: auto) builds.
FastconMacSensor = fastcon_ns.class_(
    "FastconMacSensor", text_sensor.TextSensor, cg.PollingComponent
)
FastconKeySensor = fastcon_ns.class_(
    "FastconKeySensor", text_sensor.TextSensor, cg.PollingComponent
)
FastconClearPairingButton = fastcon_ns.class_(
    "FastconClearPairingButton", button.Button
)


def validate_action_key(value):
    if (not isinstance(value, str) or len(value) != 8
            or any(char not in "0123456789abcdefABCDEF" for char in value)):
        raise cv.Invalid("Runtime mesh key must be exactly eight hexadecimal characters")
    return value.lower()


def validate_mesh_key(value):
    if value == "auto":
        return value
    return validate_hex_bytes(value)


def validate_queue_size(config):
    if config[CONF_MAX_QUEUE_SIZE] < 2:
        raise cv.Invalid("max_queue_size must be at least 2 for the two-packet group scene operation")
    return config


def validate_discovery(config):
    if config[CONF_MESH_KEY] != "auto":
        if CONF_DISCOVERY in config:
            raise cv.Invalid("discovery requires mesh_key: auto", [CONF_DISCOVERY])
        return config
    # A present discovery block was already validated by the schema above;
    # re-running it would hand already-resolved ID objects back to declare_id.
    if CONF_DISCOVERY not in config:
        config[CONF_DISCOVERY] = DISCOVERY_SCHEMA({})
    return config


CONF_MAC_SENSOR = "mac_sensor"
CONF_KEY_SENSOR = "key_sensor"
CONF_CLEAR_PAIRING = "clear_pairing"

# Operational entity ids for discovery builds. They get auto-generated names; the
# keys exist so a user can pin an id without adding a visible option.
DISCOVERY_ENTITY_SCHEMA = cv.Schema(
    {
        cv.GenerateID(CONF_MAC_SENSOR): cv.declare_id(FastconMacSensor),
        cv.GenerateID(CONF_KEY_SENSOR): cv.declare_id(FastconKeySensor),
        cv.GenerateID(CONF_CLEAR_PAIRING): cv.declare_id(FastconClearPairingButton),
    }
)

DISCOVERY_SCHEMA = cv.Schema(
    {
        cv.Optional(CONF_MAX_LIGHTS, default=4): cv.int_range(min=1, max=16),
        cv.Optional(CONF_SCAN_TIMEOUT_S, default=30): cv.int_range(min=1, max=600),
        cv.Optional(CONF_EXIT_ON_STATE, default=False): cv.boolean,
        cv.GenerateID(esp32_ble_tracker.CONF_ESP32_BLE_ID): cv.use_id(
            esp32_ble_tracker.ESP32BLETracker
        ),
    }
).extend(DISCOVERY_ENTITY_SCHEMA.schema)


def final_validate_discovery(config):
    if CONF_DISCOVERY not in config:
        return config
    full = fv.full_config.get()
    tracker = full.get("esp32_ble_tracker")
    if tracker is None or tracker["scan_parameters"]["continuous"]:
        raise cv.Invalid(
            "Auto-discovery requires esp32_ble_tracker with scan_parameters: {continuous: false}"
        )
    return config


FINAL_VALIDATE_SCHEMA = final_validate_discovery

CONFIG_SCHEMA = cv.All(
    cv.Schema(
        {
            cv.Optional(CONF_ID, default="fastcon_controller"): cv.declare_id(
                FastconController
            ),
            cv.GenerateID(esp32_ble.CONF_BLE_ID): cv.use_id(esp32_ble.ESP32BLE),
            cv.Required(CONF_MESH_KEY): _sensitive(validate_mesh_key),
            cv.Optional(CONF_DISCOVERY): DISCOVERY_SCHEMA,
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
    validate_discovery,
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

    if config[CONF_MESH_KEY] == "auto":
        cg.add_define("USE_FASTCON_DISCOVERY")
        discovery = config[CONF_DISCOVERY]
        await esp32_ble_tracker.register_ble_device(var, discovery)
        tracker = await cg.get_variable(discovery[esp32_ble_tracker.CONF_ESP32_BLE_ID])
        cg.add(var.set_discovery(
            tracker, discovery[CONF_MAX_LIGHTS], discovery[CONF_SCAN_TIMEOUT_S],
            discovery[CONF_EXIT_ON_STATE]
        ))
        cg.add(var.set_preference_key(cg.RawExpression(
            f'fnv1_hash("fastcon.discovery.{config[CONF_ID]}")'
        )))
        # Operational entities: pairing visibility and reset, discovery builds only.
        mac_sensor = cg.new_Pvariable(discovery[CONF_MAC_SENSOR])
        await cg.register_component(mac_sensor, {})
        await text_sensor.register_text_sensor(
            mac_sensor,
            {
                CONF_ID: discovery[CONF_MAC_SENSOR],
                CONF_NAME: "Paired Lights",
                CONF_ICON: "mdi:lan-connect",
                CONF_ENTITY_CATEGORY: ENTITY_CATEGORY_DIAGNOSTIC,
                CONF_DISABLED_BY_DEFAULT: False,
            },
        )
        cg.add(mac_sensor.set_controller(var))
        # The controller's save hook pushes record changes to these sensors.
        cg.add(var.set_mac_sensor(mac_sensor))
        key_sensor = cg.new_Pvariable(discovery[CONF_KEY_SENSOR])
        await cg.register_component(key_sensor, {})
        await text_sensor.register_text_sensor(
            key_sensor,
            {
                CONF_ID: discovery[CONF_KEY_SENSOR],
                CONF_NAME: "Mesh Key",
                CONF_ICON: "mdi:key-variant",
                CONF_ENTITY_CATEGORY: ENTITY_CATEGORY_DIAGNOSTIC,
                CONF_DISABLED_BY_DEFAULT: False,
            },
        )
        cg.add(key_sensor.set_controller(var))
        cg.add(var.set_key_sensor(key_sensor))
        clear_pairing = cg.new_Pvariable(discovery[CONF_CLEAR_PAIRING])
        await button.register_button(
            clear_pairing,
            {
                CONF_ID: discovery[CONF_CLEAR_PAIRING],
                CONF_NAME: "Clear Pairing",
                CONF_ICON: "mdi:link-off",
                CONF_ENTITY_CATEGORY: ENTITY_CATEGORY_CONFIG,
                CONF_DISABLED_BY_DEFAULT: False,
            },
        )
        cg.add(clear_pairing.set_controller(var))
    else:
        tracker = CORE.config.get("esp32_ble_tracker")
        if tracker is not None:
            await esp32_ble_tracker.register_ble_device(
                var, {esp32_ble_tracker.CONF_ESP32_BLE_ID: tracker[CONF_ID]}
            )
        mesh_key = int(str(config[CONF_MESH_KEY]), 16)
        key_bytes = [(mesh_key >> (i * 8)) & 0xFF for i in range(3, -1, -1)]
        cg.add(var.set_mesh_key(key_bytes))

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


@automation.register_action(
    "fastcon.set_mesh_key",
    SetMeshKeyAction,
    cv.Schema(
        {
            cv.GenerateID(): cv.use_id(FastconController),
            cv.Required(CONF_MESH_KEY): cv.templatable(_sensitive(validate_action_key)),
        }
    ),
    synchronous=True,
)
async def set_mesh_key_to_code(config, action_id, template_arg, args):
    var = cg.new_Pvariable(action_id, template_arg)
    await cg.register_parented(var, config[CONF_ID])
    key = await cg.templatable(config[CONF_MESH_KEY], args, cg.std_string)
    cg.add(var.set_key(key))
    parent = await cg.get_variable(config[CONF_ID])
    cg.add(parent.set_preference_key(cg.RawExpression(
        f'fnv1_hash("fastcon.discovery.{config[CONF_ID]}")'
    )))
    return var
