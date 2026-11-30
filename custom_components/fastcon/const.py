"""Constants for the FastCon integration."""

DOMAIN = "fastcon"

# Config entry data
CONF_BRIDGE = "bridge"
CONF_MESH_KEY = "mesh_key"

# Light subentry data
SUBENTRY_LIGHT = "light"
CONF_LIGHT_ID = "light_id"
CONF_KIND = "kind"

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
