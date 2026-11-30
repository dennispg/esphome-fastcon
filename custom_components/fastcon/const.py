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

# The ESPHome integration exposes a device's actions as esphome.<device>_<action>
ESPHOME_DOMAIN = "esphome"
SEND_RAW_SUFFIX = "_fastcon_send_raw"
DESCRIBE_SUFFIX = "_fastcon_describe"
LISTEN_SUFFIX = "_fastcon_listen"
# What a listening device hears: mac, rssi and the manufacturer data as hex
ADVERTISEMENT_EVENT = "esphome.fastcon_advertisement"
# How a device answers fastcon_describe: one event per light, group and effect
CONFIG_EVENT = "esphome.fastcon_config"
