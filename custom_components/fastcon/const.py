"""Constants for the FastCon integration."""

DOMAIN = "fastcon"

# Config entry data
CONF_BRIDGE = "bridge"
CONF_MESH_KEY = "mesh_key"
# Config entry options: light ids of bulbs that were paired from here and not added
# as lights. The bulbs keep them, so they aren't given out again.
CONF_RESERVED_LIGHT_IDS = "reserved_light_ids"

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

# The app's other device families (sockets, curtains, panels and remotes, sensors,
# gateways), from the same list. A brMesh app export can hold these next to the lights.
NON_LIGHT_DEVICE_TYPES = frozenset(
    (44181, 45124, 45485, 45495, 44180, 44167, 44164, 44165, 44166, 43474, 45746)
    + (43525, 44624, 43463, 43462, 44063, 43680, 45399, 45401, 45402, 45733, 45767)
    + (44606, 44607)
    + (43499, 44113, 44112, 44243, 44111, 44724, 44726, 44725, 45153, 45610)
    + (43473, 43472, 43461, 43733, 43734, 43459, 43518, 44199, 45764, 44211, 43981)
    + (43505, 43516, 43791, 45659, 43808, 44207, 43951, 44571, 45652, 44603, 44895)
    + (44880, 44274)
    + (43500, 45106, 10058, 44939, 21028, 45525, 44602, 21025, 43756, 43919)
)

# The oldest version of the bridge's actions and events this integration works with.
# The firmware sends its own as "protocol" (BRIDGE_PROTOCOL in fastcon_controller.h).
# Raise this only when the integration starts to need something newer.
MIN_BRIDGE_PROTOCOL = 1

# The ESPHome integration exposes a device's actions as esphome.<device>_<action>
ESPHOME_DOMAIN = "esphome"
SEND_RAW_SUFFIX = "_fastcon_send_raw"
DESCRIBE_SUFFIX = "_fastcon_describe"
LISTEN_SUFFIX = "_fastcon_listen"
# What a listening device hears: its own name, and the advertisement's mac, rssi and
# manufacturer data as hex
ADVERTISEMENT_EVENT = "esphome.fastcon_advertisement"
# How a device answers fastcon_describe: one event per light, group and effect
CONFIG_EVENT = "esphome.fastcon_config"
# Fired for each fastcon_send_raw payload once it has gone out, or was dropped, with
# the number the payload was sent with
SENT_EVENT = "esphome.fastcon_sent"
