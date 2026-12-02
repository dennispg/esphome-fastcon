"""Constants for the FastCon integration."""

DOMAIN = "fastcon"

# Config entry data
CONF_BRIDGE = "bridge"
CONF_MESH_KEY = "mesh_key"

# Light subentry data
SUBENTRY_LIGHT = "light"
CONF_LIGHT_ID = "light_id"
CONF_KIND = "kind"

# Group subentry data (it has a kind too)
SUBENTRY_GROUP = "group"
CONF_GROUP_ID = "group_id"
# Light IDs of the bulbs whose entities follow the group
CONF_MEMBERS = "members"
CONF_EFFECTS = "effects"

# Which LEDs a bulb has
KIND_RGB_CCT = "rgb_cct"
KIND_RGB_WHITE = "rgb_white"
KIND_RGB = "rgb"
KIND_CCT = "cct"
KIND_WHITE = "white"
KINDS = [KIND_RGB_CCT, KIND_RGB_WHITE, KIND_RGB, KIND_CCT, KIND_WHITE]

# The bulb type for the device type a bulb announces when it is paired: the brMesh
# app's light types by what they can do, as listed in Zoft123's ha-esp-ble-bridge.
# A type that isn't here is taken to be the most capable kind.
DEVICE_TYPE_KINDS: dict[int, str] = {
    **dict.fromkeys((43050, 44493, 43709, 44235, 44483, 44935), KIND_RGB_CCT),
    43169: KIND_RGB_WHITE,
    43168: KIND_RGB,
    **dict.fromkeys(
        (43051, 43745, 44495, 44838, 43754, 45548, 45544, 45546, 45550, 45552),
        KIND_CCT,
    ),
    **dict.fromkeys(
        (43049, 44876, 45776, 45559, 44601, 44060, 43759)
        + (45543, 45545, 45547, 45549, 45551, 45655),
        KIND_WHITE,
    ),
}

# The ESPHome integration exposes a device's actions as esphome.<device>_<action>
ESPHOME_DOMAIN = "esphome"
SEND_RAW_SUFFIX = "_fastcon_send_raw"
DESCRIBE_SUFFIX = "_fastcon_describe"
LISTEN_SUFFIX = "_fastcon_listen"
# What a listening device hears: mac, rssi and the manufacturer data as hex
ADVERTISEMENT_EVENT = "esphome.fastcon_advertisement"
# How a device answers fastcon_describe: one event per light, group and effect
CONFIG_EVENT = "esphome.fastcon_config"
# Fired for each fastcon_send_raw payload once it has gone out, or was dropped
SENT_EVENT = "esphome.fastcon_sent"
