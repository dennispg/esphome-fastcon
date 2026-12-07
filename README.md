# FastCon BLE Lights for ESPHome and Home Assistant

[![Compile](https://github.com/dennispg/esphome-fastcon/actions/workflows/compile.yml/badge.svg)](https://github.com/dennispg/esphome-fastcon/actions/workflows/compile.yml)

Control Broadlink Fastcon BLE lights, also known as brMesh, from Home Assistant through an ESP32. It should work with any light that can be controlled by the brMesh or Broadlink BLE mobile apps.

Be warned - there is also a brLight app, which might look like brMesh, but the protocol is different.

This repository holds two things:

- **An ESPHome component** (`components/fastcon`). The ESP32 sends the lights' Bluetooth commands.
- **A Home Assistant integration** (`custom_components/fastcon`). Optional and experimental. It moves the lights out of the ESP32's YAML and into Home Assistant's UI.

## Two ways to use it

Both need an ESP32 running the ESPHome component, because that is the radio. They differ in where the lights are defined.

| | Lights in ESPHome YAML | Lights in Home Assistant |
|---|---|---|
| What you install | The ESPHome component | The ESPHome component as a [radio bridge](#radio-bridge), and the integration |
| Adding or changing a light | Edit the YAML and flash the ESP32 | In Home Assistant's UI, no flashing |
| The mesh key | Found with ADB, written in the YAML | Read from a brMesh app export, or typed in |
| Bulbs from the brMesh app | Typed in one by one | Imported from the app's export |
| Pairing new bulbs | In the brMesh app | In the brMesh app, or from Home Assistant (untested) |
| Works without Home Assistant | Yes | No |
| Status | Released, in use | Experimental: new, and tried on few bulbs so far |

Pick one of the two for a given bulb, not both. You can start with YAML lights and [move them over](#moving-over-from-yaml-lights) later.

### Lights in ESPHome YAML

1. Find your [mesh key](#finding-your-mesh-key).
2. Add the component, the key and a `light:` entry for each bulb to your ESP32's ESPHome configuration, as shown under [Configuration](#configuration), and flash it.
3. Add the ESPHome device to Home Assistant. The lights come with it.

### Lights in Home Assistant

1. Flash an ESP32 as a [radio bridge](#radio-bridge): the component with `bridge: true`, and no lights or mesh key. Add the ESPHome device to Home Assistant.
2. Install the integration with [HACS](https://hacs.xyz/) and restart Home Assistant:

   [![Open your Home Assistant instance and open this repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=dennispg&repository=esphome-fastcon&category=integration)

3. Add it, and give it your brMesh app export or your mesh key:

   [![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=fastcon)

The details are under [Home Assistant Integration](#home-assistant-integration).

## Requirements

- ESP32 board (`arduino` or `esp-idf` framework)
- ESPHome 2026.3.0 or newer (CI compiles against the latest stable and beta releases every week)
- For the integration: Home Assistant 2026.2 or newer

## Supported Features

- On/Off control
- Brightness control
- RGB color control
- White mode
- Turning on and off keep the bulb's own color, like the brMesh app
- Per-light capabilities for RGB-only, white-only and single-white bulbs
- Group control (all bulbs in a group change at the same instant)
- The bulbs' built-in effects (flash and fade sequences) on group lights

## Configuration

This section and the next, [Group Control](#group-control), are about lights declared in the ESP32's YAML. For lights in Home Assistant, the ESP32 only needs the short [radio bridge](#radio-bridge) configuration.

Add the following to your ESPHome configuration:

```yaml
# ESP32 is required
esp32:
  board: esp32-s3-devkitc-1
  framework:
    type: arduino

# Required by the component. Don't add esp32_ble_tracker unless something else
# needs it: see "Bulbs don't respond" under Troubleshooting.
esp32_ble_server:

# Source configuration (follows the latest version; end it with a tag such as @v1.2.0 to stay on one release)
external_components:
  - source: github://dennispg/esphome-fastcon@main

# Controller configuration
fastcon:
  mesh_key: "12345678"    # Your mesh key in hex format

  # Optional parameters to control the advertisement protocol with their defaults:
  adv_interval_min: 0x20  # Minimum advertisement interval
  adv_interval_max: 0x40  # Maximum advertisement interval
  adv_duration: 50        # Advertisement duration in milliseconds
  adv_gap: 10             # Gap between advertisements in milliseconds
  max_queue_size: 100     # Maximum number of queued commands
  repeat_count: 1         # How many times each command is broadcast

# Light configuration (add an entry for each light)
light:
  - platform: fastcon
    id: living_room_light
    name: "Living Room Light"
    light_id: 1           # ID of the light (1-255)
    default_transition_length: 0s   # transitions would send a burst of intermediate commands

  # Optional: several bulbs switched together by one command (see Group Control)
  - platform: fastcon
    name: "Living Room"
    group_id: 1
    members: [living_room_light]
    default_transition_length: 0s

# Optional: press once to write each group's number into its member bulbs
button:
  - platform: template
    name: "Assign bulbs to their groups"
    on_press:
      - fastcon.assign_members
```

### Configuration Variables

#### Fastcon Controller

- **mesh_key** (*Required*, string): The mesh key for your Fastcon lights in hexadecimal format (8 characters/4 bytes). It can only be left out with `bridge: true`, on a controller with no lights of its own
- **id** (*Optional*, ID): The ID to use for this controller component. Defaults to "fastcon_controller"
- **bridge** (*Optional*, boolean): Also act as a [radio bridge](#radio-bridge) for Home Assistant. Defaults to false
- **adv_interval_min** (*Optional*, int): Minimum advertisement interval. Defaults to 0x20
- **adv_interval_max** (*Optional*, int): Maximum advertisement interval. Defaults to 0x40
- **adv_duration** (*Optional*, int): Duration of each advertisement in milliseconds. Defaults to 50
- **adv_gap** (*Optional*, int): Gap between advertisements in milliseconds. Defaults to 10
- **max_queue_size** (*Optional*, int): Maximum number of commands that can be queued. Defaults to 100
- **repeat_count** (*Optional*, int, 1-5): How many times each command is broadcast. Repeats go round-robin across the lights, so a bulb that misses one copy catches the next one shortly after. Defaults to 1
- **tx_power** (*Optional*, int, dBm): Advertising transmit power: one of -12, -9, -6, -3, 0, 3, 6 or 9. Try `9` if bulbs far from the controller miss commands. Defaults to the Bluetooth stack's own setting, which the controller logs at boot

If the Bluetooth controller rejects an advertisement, the log shows a `fastcon.controller` warning such as `failed to start advertising (status N)`. Without it, a command that never went out would look the same in the logs as one that did.

The queue keeps at most one pending command per light: a newer command for a light replaces one that is still waiting (including a pending repeat), so stale states never pile up behind each other and lights always end in the latest state.

### Tuning for speed and reliability

The defaults are deliberately conservative. With 8 bulbs, this combination made every command land on the first tap while roughly halving the time for all bulbs to change (about 0.26 s for the first copy to reach all 8, versus about 0.42 s with the defaults). It needs a controller that isn't scanning (see [Troubleshooting](#troubleshooting)):

```yaml
fastcon:
  mesh_key: "12345678"
  adv_interval_min: 0x20  # 20 ms, the shortest advertising interval Bluetooth allows
  adv_interval_max: 0x20
  adv_duration: 35        # about 2 advertising events per send
  adv_gap: 2
  repeat_count: 2         # every command twice, round-robin across the lights

light:
  - platform: fastcon
    name: "Light 1"
    light_id: 1
    default_transition_length: 0s   # transitions would queue a burst of intermediate commands
```

If bulbs miss commands with these settings, raise `adv_duration` (100-200 ms) or set `tx_power: 9`. Group lights send one command for the whole group, so even slow settings stay quick for them.

Note: the ESP32's Bluetooth stack rejects advertising intervals below 0x20, so values like 0x06 fail to advertise.

#### Fastcon Light

Each light is either a single bulb (`light_id`) or a group (`group_id`). Use exactly one of the two.

- **light_id** (*Optional*, int): The ID of a single bulb (1-255)
- **group_id** (*Optional*, int): A group number (0-255), controlled with a single broadcast. `0` is the brMesh app's "All" group. See [Group Control](#group-control)
- **members** (*Optional*, list of light IDs): Group lights only. The single-bulb lights in this group, so their entities follow the group's state. Group `0` without `members` follows every single-bulb light
- **supports_white** (*Optional*, boolean): Set to `false` for RGB-only bulbs, which have no white LEDs. Home Assistant then offers only the color wheel, and white comes from the RGB channels. Defaults to `true`
- **supports_rgb** (*Optional*, boolean): Set to `false` for white-only bulbs, which have only cold/warm white LEDs. Home Assistant then offers only color temperature. Defaults to `true`
- **supports_color_temperature** (*Optional*, boolean): Set to `false` for bulbs with a single white and no adjustable color temperature (the brMesh app offers just one "white"). Home Assistant then offers the color wheel and a white button, but no color temperature slider. Has no effect when `supports_white` is `false`. Defaults to `true`
- **effects** (*Optional*, list): ESPHome light effects. Group lights can also use the bulbs' own effects with `fastcon_scene`. See [Built-in effects](#built-in-effects)
- **name** (*Required*, string): The name for the light entity
- **id** (*Optional*, ID): The ID to use for this light component
- **controller_id** (*Optional*, ID): The ID of the controller to use. Defaults to "fastcon_controller"

Like the brMesh app, turning a light on or off at the brightness it already had doesn't send a color: the bulb keeps whatever color it last had. Changing the brightness (also turning on at a new one) sends the light's color along with it, because some bulbs ignore a brightness sent on its own. On a group light, that means dimming the group also gives every bulb in it the group's color. A color is also sent when you change it, or when you pick the color a light that is already on already has, which re-applies it (for example to a group whose bulbs were changed one by one). If you change a bulb's color in the brMesh app, Home Assistant keeps showing the old color until you set one from Home Assistant.

## Group Control

The bulbs store a group number, and a group command is a single broadcast that every bulb in the group obeys, so they all change at the same instant instead of one after another. Group `0` is the brMesh app's "All" group and reaches every bulb with no setup.

Add a light with `group_id` to control a whole group as one entity:

```yaml
light:
  - platform: fastcon
    id: living_room_1
    name: "Living Room 1"
    light_id: 1
    default_transition_length: 0s
  - platform: fastcon
    id: living_room_2
    name: "Living Room 2"
    light_id: 2
    default_transition_length: 0s

  - platform: fastcon
    name: "Living Room"
    group_id: 1
    members: [living_room_1, living_room_2]
    default_transition_length: 0s
  - platform: fastcon
    name: "All Lights"
    group_id: 0                     # every bulb, no setup needed
    default_transition_length: 0s
```

When a group light changes, its new state is mirrored onto its members' entities without sending anything more to those bulbs, so Home Assistant stays in sync. A group without `members` still controls its bulbs, but their entities won't follow along (except group `0`, which mirrors to every single-bulb light).

At boot, a group light only restores its own entity's state. It doesn't broadcast it, so each bulb keeps its own restored state.

### Putting bulbs in a group

The bulbs decide which group broadcasts they obey: each bulb stores a group number. `members` only tells ESPHome which entities to keep in sync. The bulbs never report their group back, so the two have to match.

Groups you set up in the brMesh app work as they are, as long as you use the same group number. Otherwise, press a button with `fastcon.assign_members` once. It writes each group's number into every bulb in that group's `members`, for all your group lights at once:

```yaml
button:
  - platform: template
    name: "Assign bulbs to their groups"
    on_press:
      - fastcon.assign_members
```

To assign just one group, give its light's `id`:

```yaml
light:
  - platform: fastcon
    id: living_room
    name: "Living Room"
    group_id: 1
    members: [living_room_1, living_room_2]

button:
  - platform: template
    name: "Assign Living Room bulbs to their group"
    on_press:
      - fastcon.assign_members: living_room
```

The bulbs remember their group, so you only need to press it again after changing `members`. Group `0` and groups without `members` are skipped, since there's nothing to write. It isn't known yet whether a bulb can belong to more than one group, so assigning a bulb to a new group may take it out of its old one. The config check warns if a bulb is listed in more than one numbered group. If a bulb doesn't respond, press it again, or set `repeat_count` on the controller.

To write a group into a single bulb, use `fastcon.set_group`. Group `0` removes the bulb from its group:

```yaml
    on_press:
      - fastcon.set_group:
          light_id: 2
          group_id: 1
```

Group numbers 253-255 are reserved by the app (temporary groups), and 193-252 are used for its sensor groups, so pick groups from 1-192.

### Built-in effects

The bulbs have their own flash and fade effects. Starting one takes a single group command, after which the bulbs run it by themselves with no further Bluetooth traffic. Add them to a group light as `fastcon_scene` effects, and pick them from the light's effect list like any other ESPHome effect:

```yaml
light:
  - platform: fastcon
    name: "Living Room"
    group_id: 1
    effects:
      - fastcon_scene:
          name: "Red Flash"
          mode: flash
          speed: 60
          steps: [red, "off"]
      - fastcon_scene:
          name: "Rainbow Fade"
          mode: fade
          steps: [red, yellow, green, cyan, blue, magenta]
```

- **name** (*Optional*, string): The effect's name. Defaults to `Scene`
- **mode** (*Optional*, `flash` or `fade`): `flash` jumps between the steps, `fade` fades between them. Defaults to `fade`
- **speed** (*Optional*, int, 1-100): Higher is faster. Defaults to 50
- **steps** (*Required*, list, 1-9 entries): The colors to go through. Each is one of `off`, `red`, `green`, `blue`, `yellow`, `cyan`, `magenta` (or `purple`), `white`, `warm_white`, `cold_white`, or a number from `0x00` to `0x1F` made by adding `0x01` blue, `0x02` red, `0x04` green, `0x08` warm white and `0x10` cold white. Quote `"off"`, or YAML may read it as `false` (which also works)

`fastcon_scene` only works on group lights (with `group_id`), since the bulbs only accept this command for a group. Starting an effect sends an "on" to the group first, so it also works from off.

While an effect runs, the group light doesn't send color or brightness changes, because any steady-color command ends the effect on the bulbs. Those changes are kept and go out when the effect is stopped: setting the effect back to None sends the group's current color, and turning the light off always goes out. The members' entities aren't changed when an effect starts.

### Protocol notes

These layouts were worked out by analysing the brMesh Android app (5.92), for interoperability with the author's own lights. All use command type 5 and the same packet format as single-light control; only the inner payload differs:

| Command | Inner payload |
|---|---|
| Group control | `((len+3)<<4)\|3`, `2A A8` (light device type), group, then 1- or 6-byte light data |
| Built-in effect | `((k+2)<<4)\|0x0C`, group, speed (in 1/64 s ticks), then k steps (up to 9; first step `\| 0x40`, plus `\| 0x80` for flash) |
| Set a bulb's group | `21`, light id, group (forward bit clear) |

## Radio Bridge

**Experimental.** With `bridge: true` the controller also sends payloads that something else has built. It is meant for a Home Assistant integration that keeps the mesh key and the protocol on its side and uses the ESP32 only as the radio. Lights declared in YAML keep working exactly as before, and both share one command queue.

```yaml
api:
  custom_services: true   # lets the component add its own actions

fastcon:
  bridge: true
  # mesh_key is only needed if you also declare lights here
```

This adds two actions to the device in Home Assistant: `fastcon_send_raw`, described here, and [`fastcon_describe`](#reporting-the-yaml-lights). With `esp32_ble_tracker` there is a third, [`fastcon_listen`](#listening).

`esphome.<device name>_fastcon_send_raw` takes three arguments, all required:

- **key** (int, 0 or higher): which queue slot to use. A newer payload with the same key replaces one that is still waiting, the same way a newer command for a light replaces an older one. Use one key per bulb or group, so fast changes such as dimming don't pile up.
- **data** (string): the payload as hex, 1 to 24 bytes. This is the manufacturer data that follows the company id `F0 FF`, already encrypted and whitened. The controller sends it unchanged.
- **seq** (int): any number of your choosing. It comes back in the event that reports what became of this payload, to tell payloads sent under one key apart.

```yaml
action: esphome.fastcon_bridge_fastcon_send_raw
data:
  key: 1
  data: "5a1c0e..."
  seq: 42
```

`repeat_count`, `adv_duration` and the other timing options apply to these payloads too. From a lambda, the same call is `id(fastcon_controller).send_raw(key, {0x5a, 0x1c, ...})`, with the seq as an optional third argument.

The device then fires an `esphome.fastcon_sent` event in Home Assistant:

- **device**: the ESPHome device's name
- **key**: the key the payload was sent with
- **seq**: the seq it was sent with
- **result**: `sent` once the payload has gone out on the radio (with `repeat_count`, after the first time), or `dropped` if it never will. A payload is dropped when it is refused on arrival (a negative key, data that is not hex or not 1 to 24 bytes), when the queue is full, or when the Bluetooth controller has rejected it three times. Each case also logs a warning.
- **protocol**: the version of the bridge's actions and events, currently `1`. It goes up when a change to them needs the other side to change too. The last `esphome.fastcon_config` event carries it as well.

Every payload gets one event, with two exceptions. A payload that was replaced by a newer one with the same key gets none; the newer one does. And nothing is fired while no API client is connected. `sent` means the bridge transmitted it, not that a bulb received it.

### Listening

Add `esp32_ble_tracker` and the bridge can also report what the bulbs send:

```yaml
esp32_ble_tracker:
  scan_parameters:
    continuous: false   # scanning all the time gets in the way of sending
    active: false

fastcon:
  bridge: true
```

This adds the action `esphome.<device name>_fastcon_listen`, with one argument:

- **seconds** (int, 1 to 300): how long to listen. Calling it again restarts the window. A longer time is shortened to 300, with a warning in the log.

While the window is open, each FastCon advertisement heard (manufacturer data with company id `F0 FF`) fires an `esphome.fastcon_advertisement` event in Home Assistant with:

- **device**: the name of the ESPHome device that heard it, to tell bridges apart
- **mac**: the sender's address, such as `A4:C1:38:12:34:56`
- **rssi**: signal strength in dBm
- **data**: the payload as hex, exactly as received

Bulbs repeat each advertisement many times, so an identical one from the same sender is reported at most once a second. Nothing is reported outside a listen window, or while no API client is connected.

With `continuous: false` the window starts a scan and stops it when it closes. If your tracker scans continuously for another component, the window uses that scan and leaves it running. Commands can still be sent while listening, but the radio is shared, so bulbs are more likely to miss them. Keep windows short. From a lambda, the same call is `id(fastcon_controller).listen(10)`.

### Reporting the YAML lights

The action `esphome.<device name>_fastcon_describe` reports the lights, groups and `fastcon_scene` effects declared in the device's YAML, so the Home Assistant integration can import them. It takes one argument:

- **request** (int): any number. It comes back in each answer, to tell the answers to different requests apart.

The device answers with `esphome.fastcon_config` events, one for each light, group and effect, then one of type `done`:

| `type` | Other fields |
|---|---|
| `light` | `name`, `light_id`, and `rgb`, `white`, `color_temperature` (the three `supports_*` options, as `1` or `0`) |
| `group` | `name`, `group_id`, `members` (light IDs separated by commas), and the same three options |
| `effect` | `group_id`, `name`, `mode` (`flash` or `fade`), `speed`, `steps` (hex, one byte per step) |
| `done` | `lights` and `groups`: how many of each were reported, and `mesh_key` (8 hex characters) if the controller has one |

A request that arrives while another is still being answered is answered after it. Up to four can wait; a further one is ignored with a warning in the log.

The mesh key is included so the integration can take the lights over without it being typed in again. It goes to whoever can call the action. That is whoever can already control these lights through the device, but the key also lets them control the bulbs without it, so this is one more reason to set an API encryption key.

### Sharing bulbs with YAML lights

If a bulb is controlled both by a YAML light and through the bridge, each side only knows about its own commands, so their states will drift apart. Give each bulb one owner.

The action can be called by anything that can reach the device's API, so set an [API encryption key](https://esphome.io/components/api/) as usual.

## Home Assistant Integration

**Experimental.** It is new, and has been tried on few bulbs so far. This repository also holds a Home Assistant integration, in `custom_components/fastcon`. With it, lights are added and changed in Home Assistant's UI, and the ESP32 only needs flashing once, as a [radio bridge](#radio-bridge). The integration keeps the mesh key and builds the commands; the ESP32 sends them.

Use it or the YAML lights above for a given bulb, not both.

### Setting it up

1. Flash an ESP32 with `bridge: true` (see [Radio Bridge](#radio-bridge)) and add the device to Home Assistant. A complete configuration for a bridge:

   ```yaml
   esp32:
     board: esp32dev

   wifi:
     ssid: !secret wifi_ssid
     password: !secret wifi_password

   api:
     custom_services: true

   esp32_ble_server:

   # Only needed to pair new bulbs from Home Assistant
   esp32_ble_tracker:
     scan_parameters:
       continuous: false
       active: false

   external_components:
     - source: github://dennispg/esphome-fastcon@main

   fastcon:
     bridge: true
   ```

2. Install the integration. With [HACS](https://hacs.xyz/), this button opens the repository there. Choose **Download**, then restart Home Assistant.

   [![Open your Home Assistant instance and open this repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=dennispg&repository=esphome-fastcon&category=integration)

   If the button doesn't work for you: in HACS, add `https://github.com/dennispg/esphome-fastcon` as a custom repository of type *Integration* and install "Broadlink FastCon BLE Lights". Without HACS: copy `custom_components/fastcon` into the `custom_components` folder of your Home Assistant configuration and restart.

3. Add the integration with this button, or go to **Settings > Devices & services > Add integration** and pick **Broadlink FastCon**.

   [![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=fastcon)

4. Pick where the mesh's lights should come from:
   - **The brMesh app.** Paste its Share QR code's text, or give its backup file. The mesh key is read from it, and its lights are added with their names, IDs and bulb types. See [Importing from the brMesh app](#importing-from-the-brmesh-app).
   - **The lights in the bridge's ESPHome YAML.** For a bridge that still has its `mesh_key:` and `light:` entries. The bridge reports its mesh key, lights, groups and effects, so there is nothing to type. See [Moving over from YAML lights](#moving-over-from-yaml-lights). The YAML itself can't be pasted in.
   - **Nowhere yet.** Type the mesh key. Then, on the FastCon entry, use **Add light** for each bulb (a name, its light ID from 1 to 255, and which LEDs it has) and optionally **Add group** for each group (a name, the group ID, its member lights and its effects).

Lights and groups can be changed later from their menu on the FastCon entry.

The bridge's firmware doesn't have to be updated with the integration. The bridge tells Home Assistant which version of its actions and events it has, and the integration knows the oldest one it works with. Only when the bridge is older than that does it need flashing again: Home Assistant then shows a repair under **Settings > System > Repairs** that names the bridge, and using a light gives an error that says the same.

### Importing from the brMesh app

**Untested with a real export.** The reading follows [ha-esp-ble-bridge](https://github.com/Zoft123/ha-esp-ble-bridge), which imports real exports, and is tested against files built the same way. If yours isn't read correctly, please report it.

Pair your bulbs in the brMesh app as usual. The integration then reads either of two things from the app. Which one your version of the app offers varies:

- **The Share QR code.** The app shows it to hand the mesh to another phone. Read the code's text and paste it into the setup form's "Or the export as text" field. To read it on the same phone, take a screenshot and open it with something that reads QR codes from pictures, such as Google Lens or the iPhone's Photos app, then copy the text. It is a long run of letters and digits, not a web address.
- **The backup file.** Some versions have an export that saves a file named `BRMESH_BACKUP…`. Upload it in the setup form, or paste its contents.

The QR code holds the mesh key and each bulb's name, light ID and type, but no groups. It also only tells six bulb types apart, so check each light's bulb type afterwards. The backup file holds the groups too.

What comes across:

| In the export | In Home Assistant |
|---|---|
| The mesh key | The mesh's key |
| Each bulb's name, light ID and type | A light with that name, ID and bulb type |
| Each group's name and number, and which group each bulb is in (backup file only) | A group with those bulbs as members |

What doesn't:

- Effects. The app's scenes are not read, so add [effects](#built-in-effects) to a group by hand.
- Devices that are not lights (sockets, curtains, panels, sensors, gateways), and bulbs with a light ID above 255. They are listed as left out, at setup before the mesh is created.
- The app's second mesh, for lamps with a radar sensor. It has its own key.
- A bulb of a type the integration doesn't know is added as a color bulb with warm and cold white. Change it from the light's menu if that is wrong.

The groups need no **Assign members** press, since the app already wrote each group's number into its bulbs.

To add bulbs you paired in the app later, export again and choose **Configure > Import lights from the brMesh app** on the FastCon entry. It offers the lights and groups that aren't in Home Assistant yet.

It also lists the lights and groups that Home Assistant has already and that the export describes differently: another name, bulb type or set of members. Each line says what would change, and nothing changes unless you pick it, so what you changed in Home Assistant on purpose stays. A group's effects are never touched, since the export doesn't hold them.

An export with a different mesh key is refused there. If the app gave your mesh a new key, change the key with **Reconfigure** on the mesh's menu. If it is another mesh, add it as its own.

The export is encrypted with a key that is the same in every copy of the app, so anyone who has the file has your mesh key. Treat it like the key.

### Moving over from YAML lights

If the ESP32 already has your lights in its YAML, the integration can read them from it, so nothing has to be typed in again:

1. Add `bridge: true` (and `custom_services: true` under `api:`) to the configuration, keep the lights as they are, and flash.
2. Set up the integration as above. Choose **The lights in the bridge's ESPHome YAML** and pick that device as the bridge. It reports its mesh key along with its lights, so there is nothing to type.
3. Everything the device declares is added: names, IDs, bulb types, group members and `fastcon_scene` effects. Other effects and options such as transitions don't come across. Delete any light or group you don't want from its menu.
4. Remove the `light:` entries from the ESP32's configuration (and `mesh_key`, if you like) and flash again.

For a mesh that is already set up, **Configure > Import lights from the bridge** on the FastCon entry does the same, and lets you pick which of the lights and groups not yet in Home Assistant to add. Lights and groups that the YAML describes differently from Home Assistant are listed too, and are only changed if you pick them. A bridge whose YAML holds another mesh key than the mesh's is refused.

If two lights in the YAML share a light ID, the first is taken and the other is listed as left out.

Between steps 3 and 4 each bulb has two entities in Home Assistant, the old ESPHome one and the new one. They work, but each only knows about its own commands.

Automations, scenes and dashboards refer to a light by its entity ID, so the way to keep them working is to give each new light the old one's entity ID:

1. After step 4, the old entities are gone from the ESPHome device. If some are left as unavailable, delete them.
2. Open each new light, go to its settings and change its entity ID to the one the old light had, for example `light.fastcon_bridge_desk` instead of `light.desk`.

History is kept per entity ID, so it should carry on under the old ID as well. That has not been tried here.

### What it does today

- Single bulbs: on/off, brightness, color, color temperature and white, with the same rules as the YAML lights (a plain on or off keeps the bulb's own color, and dimming sends the color along). White-only bulbs are covered by two bulb types: *Warm and cold white* and *Single white*.
- Transitions and flash. A `transition:` is sent as a run of commands a quarter of a second apart (at most 50 of them), so it is coarser than a wired light's. It needs a known color to fade from; without one the light changes at once. `flash: short` shows for 2 seconds and `flash: long` for 10, then the light goes back to what it showed.
- Groups: one broadcast for the whole group, shown on the members' entities without sending to them again. Group `0` reaches every bulb. See [Group Control](#group-control) for how groups work on the bulbs.
- A group with a number and members gets an **Assign members** button, which writes the group's number into each member bulb. Press it once after adding the group or adding members to it. A bulb that is taken out of a group, or whose group is removed, is told so by itself. A bulb keeps one group number, so a light can be a member of one numbered group (and of group `0`).
- The bulbs' built-in effects, on groups, picked from the light's effect list. They are written like the YAML `fastcon_scene` effects: a name, a mode, a speed and steps.
- The same effects on a single bulb, set up in the light's own form. **Untested on real bulbs**: the packet is the group's with one field changed, as [zentik-fr's esphome-brmesh](https://github.com/zentik-fr/esphome-brmesh) captured the app sending it. The YAML lights don't have this.
- Lights show as unavailable while the bridge's ESPHome device is not connected to Home Assistant.
- The bulbs never confirm anything, so the state shown is what was last sent. The bridge does report when a command has gone out on the radio, and the state changes then. If the bridge dropped the command, because its queue was full or its radio refused, the action fails with an error and the light keeps showing what it showed.
- A light that has never been given a color has none to send. Dimming it, or ending an effect on it, then sets a white: warm and cold white in equal parts on bulbs that have both.

Two actions are there for automations, under **Developer tools > Actions** as well:

- `fastcon.set_group` writes a group number into a single bulb. `group_id: 0` takes it out of its group. It writes to the bulb only; the group's members in Home Assistant stay as they are.
- `fastcon.assign_members` does what a group's **Assign members** button does. Target several groups to do them all.

The bridge's own ESPHome actions don't replace these. `fastcon_send_raw` takes a finished, encrypted payload, and the `fastcon.set_group` action of the YAML component only exists inside the ESP32's own automations.

What differs from the YAML lights:

- Picking a color or brightness while an effect runs ends the effect and shows that color. The YAML lights hold such changes back until the effect is stopped.
- A group command can't remove an older command for one of its members that is still waiting on the ESP32, so in a quick burst that older command may go out after it.
- Effects are the bulbs' own. ESPHome's effects (pulse, strobe, random and so on) have no counterpart.
- What ran on the ESP32 is gone: `restore_mode`, and `on_turn_on` or `on_state` triggers. Use Home Assistant automations.
- `repeat_count`, `adv_duration`, `tx_power` and the queue size stay in the bridge's YAML. See [Tuning for speed and reliability](#tuning-for-speed-and-reliability).

Each light and group is a device in Home Assistant, shown as connected through the bridge's ESPHome device.

When something needs your attention, it shows under **Settings > System > Repairs**: a bridge that is no longer among the ESPHome devices (renamed, removed, or flashed without `bridge: true`), or one whose firmware is too old.

### Pairing new bulbs

**Untested on real bulbs.** The packets are built the way [ha-esp-ble-bridge](https://github.com/Zoft123/ha-esp-ble-bridge) builds them, which pairs real lamps, and the decoders read two packets captured off the air correctly. But no bulb has been paired with this code yet. If you try it, please report how it goes.

The bridge has to be able to listen, so its ESPHome configuration needs `esp32_ble_tracker` (see [Listening](#listening)). Then:

1. Reset the bulbs you want to add, so they are in pairing mode (usually by switching them off and on several times, until they blink), and leave them on.
2. On the FastCon entry, choose **Configure > Pair new bulbs**.
3. For 30 seconds the integration asks bulbs to identify themselves. It first listens to the mesh for a few seconds. Each reset bulb that answers is then given a free light ID and the mesh's key, and is expected to answer with that key. Leave the window open until the search is over.
4. Pick which of the bulbs that were paired to add as lights. Each gets the bulb type it reported. Rename them, or change the type, from each light's menu.

Things to know:

- Bulbs that are in a mesh answer too, with that mesh's key. They are left alone, whether they are yours or a neighbor's. To move such a bulb here, reset it first.
- Any reset FastCon bulb within range is taken, including a neighbor's. Pair when only your own have been reset.
- If bulbs aren't found, let the bridge listen more of the time while pairing, with `interval: 50ms` and `window: 25ms` under the tracker's `scan_parameters` (the values ha-esp-ble-bridge uses).
- The brMesh app doesn't know about bulbs paired here. To use both, pair in the app and [import its export](#importing-from-the-brmesh-app), or add the light by hand.
- A bulb listed as "no answer" was given its ID and key but wasn't heard afterwards. It may still have been paired: add it and try it.
- A bulb that was given a light ID keeps it, also if you don't add it as a light or close the window. Its ID is kept aside and not given to another bulb. To use the bulb later, add a light with that ID by hand. To free the bulb, reset it.
- A light ID counts as taken if a light in Home Assistant has it, if a bulb paired earlier was given it, or if a bulb of this mesh is heard using it during the search. The last one is what protects bulbs you paired in the app and never added to Home Assistant, and it only works for bulbs that are on and in range. Import or add those bulbs first if you can.

### Replacing a bulb

**Untested on real bulbs**, like pairing. When a bulb breaks and is swapped, or a bulb was reset, **Configure > Replace a light's bulb** gives the new bulb the light's ID. The light keeps its entity, history, automations and groups.

1. Take the old bulb out, or reset it. Two bulbs with one light ID answer as one.
2. Reset the new bulb and leave it on. It has to be the only reset bulb in range.
3. Choose **Configure > Replace a light's bulb** on the FastCon entry and pick the light.

The new bulb gets the light's ID and the mesh's key. If the light is in a numbered group, the group's number is written into the bulb, and if the bulb reports another type than the light has, the light's bulb type is changed to it. Nothing is changed when more than one reset bulb answers, or when a bulb of the mesh still answers with the light's ID.

### Reporting a problem

Two things help with a report:

- **Diagnostics.** On the FastCon entry, choose **Download diagnostics** from the menu. The file lists the mesh's lights and groups and the bridge's state. The mesh key is left out of it.
- **Debug logging.** On the integration's page, choose **Enable debug logging**, repeat what went wrong, then disable it to download the log. It records what an export or a bridge's report held, which bulbs answered a pairing search and which light IDs they were given, and payloads the bridge dropped or didn't report. The mesh key is never logged.

### When it doesn't work

- **Every light is unavailable.** The bridge's ESPHome device is offline, or Home Assistant no longer finds it. Check the device under **Settings > Devices & services > ESPHome**, and look under **Repairs**. If the bridge was renamed or replaced, pick the new one with **Reconfigure** on the mesh's menu.
- **No radio bridge is found at setup.** The device needs `bridge: true` under `fastcon:` and `custom_services: true` under `api:`, and has to be connected to Home Assistant.
- **A light gives an error about an older fastcon component.** Update the component on the bridge and flash it again. See the repair that names the bridge.
- **Commands fail with "dropped".** The bridge's queue was full, or its Bluetooth controller refused. Send less at once, or see [Tuning for speed and reliability](#tuning-for-speed-and-reliability).
- **The state in Home Assistant is right but the bulb did nothing.** Bulbs never confirm. Check the light ID, the mesh key and the distance to the bridge, and see [Troubleshooting](#troubleshooting): what applies to the YAML lights' radio applies to the bridge.
- **A group's bulbs don't follow it.** Press the group's **Assign members** button once, with the bulbs on.
- **Pairing finds nothing.** The bulbs have to be reset and on, and the bridge needs `esp32_ble_tracker`. See [Pairing new bulbs](#pairing-new-bulbs).

### Developing

The integration's tests compare its packets with ones produced by the component's C++ code, and run the config flow and lights against a stand-in bridge:

```sh
uv run --no-project --python 3.13 --with pytest-homeassistant-custom-component pytest
```

## Finding Your Mesh Key

The mesh key is crucial for controlling your Fastcon BLE lights. To find your light's mesh key, you first need to setup your devices using an Android device. The app generates a unique mesh key that will be used with all lights that are set up in the app.

With the Home Assistant integration you don't need to find it yourself: the integration reads it from the [app's export](#importing-from-the-brmesh-app). For lights in ESPHome YAML, use ADB as follows.

Once the lights are setup, you can use ADB to connect to your phone and you may use the following command to extract the mesh key.

```bash
adb logcat | { grep -m 1 -o 'jyq_helper: .* payload:.\{24\},[[:space:]]*key:[[:space:]]*.\{8\}' | awk '{print $NF}'; kill -2 $(pgrep -P $$ adb); }
```

or on Windows (PowerShell):

```powershell
adb logcat | Select-String -Pattern 'jyq_helper: .* payload:.{24},\s*key:\s*.{8}' | ForEach-Object {
    if ($_ -match 'key:\s*(\S{8})') { $matches[1] }
} | Select-Object -First 1
```

While running the above, open the app and toggle a light on and off. The command should then output your mesh key. If it keeps running after printing the key, press Ctrl+C.

If more than one device is connected to ADB, add `-s <device>` after `adb` (see `adb devices`).

Use the key exactly as printed: it's already in the hex format `mesh_key` expects.

## Troubleshooting

**Bulbs don't respond**, or only respond some of the time:

- **Remove `esp32_ble_tracker:`** unless another component needs it. By default it scans continuously, which takes radio time away from advertising, so bulbs miss most commands. If you do need it, set `scan_parameters: continuous: false`.
- Check the log for `fastcon.controller` warnings. A warning there means the Bluetooth controller rejected a command, which the log otherwise wouldn't show.
- Give each command more airtime: raise `adv_duration` (try 100-200), set `repeat_count: 2`, or set `tx_power: 9`.
- Make sure the brMesh app still controls the bulbs, and that the mesh key is the one the app uses now. Resetting or re-pairing bulbs can create a new mesh.

**Color temperature or white does nothing.** The bulbs may not have those LEDs. If the brMesh app only shows a color wheel (plus at most one "white" preset), set `supports_color_temperature: false`. If it has no white at all, set `supports_white: false`. See [Fastcon Light](#fastcon-light).

**Which `light_id` is which bulb?** Lights are usually numbered 1, 2, 3, … in the order they were added in the brMesh app. Turning each one on from ESPHome is the quickest way to check.

**An entity shows a different color than the bulb.** Bulbs don't report their state, so Home Assistant shows what ESPHome last sent. A color changed in the brMesh app won't appear in Home Assistant.

## Acknowledgments

This component builds upon the reverse engineering and hard work of several others who must be acknowledged and thanked:

### Protocol Reverse Engineering

The foundational protocol reverse engineering work was done by [Mooody](https://mooody.me/posts/2023-04/reverse-the-fastcon-ble-protocol/), who provided detailed analysis of the Fastcon BLE protocol, including packet structure and encryption methods. https://mooody.me/posts/2023-04/reverse-the-fastcon-ble-protocol/

The group control, set-group and built-in effect frame formats were decoded by [leon101noel](https://github.com/leon101noel), and the group format was independently confirmed by [oriolfda](https://github.com/oriolfda/esphome-fastcon).

The pairing exchange the Home Assistant integration uses (scan, identity, assign and heartbeat) was worked out from the brMesh app by [Zoft123](https://github.com/Zoft123/ha-esp-ble-bridge) in ha-esp-ble-bridge, a project that grew out of this component. The integration builds its pairing packets the same way, and its table of bulb types by device type comes from there too. So does its reading of the brMesh app's export: the file formats and the app's encryption key. [AdysTech](https://github.com/AdysTech/br-mesh-controller)'s byte-level captures document the same exchange. [clsferguson](https://github.com/clsferguson) brought both to this project in #26, with a first implementation. Two captured packets published in [tofuweasel](https://github.com/tofuweasel/esphome-fastcon)'s fork confirmed the identity and heartbeat layouts, and serve as the integration's test vectors.

### Contributors

Thank you to everyone who kept this project going with pull requests, forks and bug reports:

- [leon101noel](https://github.com/leon101noel): group control, the bulbs' built-in effects, the plain turn-on and white mode fixes, and the one-command-per-light queue with `repeat_count` (#12, #13, #14)
- [pascal1404](https://github.com/pascal1404): the compile fix for newer ESPHome versions (#8)
- [codeclinic](https://github.com/codeclinic): the Windows mesh key instructions (#5), and detailed bug reports and testing
- [oriolfda](https://github.com/oriolfda/esphome-fastcon): an independent group control implementation that confirmed the frame format
- [brownnath2000](https://github.com/brownnath2000/esphome-fastcon-repeat): per-light color capability flags, the basis for `supports_rgb` / `supports_white`
- [hoogiesngrinderz](https://github.com/hoogiesngrinderz/esphome-fastcon-repeat): sending commands more than once for bulbs that miss them
- [zentik-fr](https://github.com/zentik-fr/esphome-brmesh): research into effects and the white mode payload
- [clsferguson](https://github.com/clsferguson): the auto-discovery proposal that led to the radio bridge and the Home Assistant integration, and the research it gathered on pairing (#26)
- [Zoft123](https://github.com/Zoft123/ha-esp-ble-bridge): ha-esp-ble-bridge, whose working pairing and app export import the integration's follow
- [tofuweasel](https://github.com/tofuweasel/esphome-fastcon), building on [scross01](https://github.com/scross01/esphome-fastcon) and [brett-todd](https://github.com/brett-todd/esphome-fastcon): a fork that kept builds working for many users, plus native pairing work

### Implementation References

- [ArcadeMachinist's brMeshMQTT](https://github.com/ArcadeMachinist/brMeshMQTT) - This work was crucial in helping me understand the practical implementation details of the protocol. https://github.com/ArcadeMachinist/brMeshMQTT

### Community Resources

- [Home Assistant Community Thread](https://community.home-assistant.io/t/brmesh-app-bluetooth-lights/473486/102)

This ESPHome component adapts and/or takes heavy inspiration from all of these works to run directly on ESP32 devices, allowing for native integration with Home Assistant without requiring additional bridges or MQTT brokers. A huge thank you to all those who contributed to my understanding of the Fastcon BLE protocol.

## License

This project is licensed under the MIT License - see the LICENSE file for details.
