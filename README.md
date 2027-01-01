![Bermuda Logo](img/logo@2x.png)

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=agittins&repository=bermuda&category=Integration)

# Bermuda BLE Trilateration

- Track bluetooth devices by Area (Room) in [Home Assistant](https://home-assistant.io/), using [ESPHome](https://esphome.io/) [Bluetooth Proxies](https://esphome.io/components/bluetooth_proxy.html) and Shelly Gen2 or later devices.

- (experimental) Estimate device positions! Like, on a map. Roughly. See [Trilateration (experimental)](#trilateration-experimental).


[![GitHub Release][releases-shield]][releases]
[![GitHub Activity][commits-shield]][commits]
[![License][license-shield]](LICENSE)
[![HomeAssistant Minimum Version][haminverbadge]][haminver]
[![pre-commit][pre-commit-shield]][pre-commit]
[![Black][black-shield]][black]
[![hacs][hacsbadge]][hacs]
[![Project Maintenance][maintenance-shield]][user_profile]
[![Discord][discord-shield]][discord]
[![Community Forum][forum-shield]][forum]

[![GitHub Sponsors][sponsorsbadge]][sponsors]
[![BuyMeCoffee][buymecoffeebadge]][buymecoffee]
[![Patreon Sponsorship][patreonbadge]][patreon]


## What it does:

Bermuda aims to let you track any bluetooth device, and have Home Assistant tell you where in your house that device is. The only extra hardware you need are esp32 devices running esphome that act as bluetooth proxies. Alternatively, Shelly Plus devices can also perform this function.

- Area-based device location (ie, device-level room prescence) is working reasonably well.
- Creates sensors for Area and Distance for devices you choose
- Supports iBeacon devices, including those with randomised MAC addresses (like Android phones running HA Companion App)
- Supports IRK (resolvable keys) via the [Private BLE Device](https://www.home-assistant.io/integrations/private_ble_device/) core component. Once your iOS device (or Android!) is set up in Private BLE Device, it will automatically receive Bermuda sensors as well!
- Creates `device_tracker` entities for chosen devices, which can be linked to "Person"s for Home/Not Home tracking
- Configurable settings for rssi reference level, environmental attenuation, max tracking radius
- Provides a comprehensive json/yaml dump of devices and their distances from each bluetooth
  receiver, via the `bermuda.dump_devices` service.

## What you need:

- Home Assistant. The current release of Bermuda requires at least ![haminverbadge]
- One or more devices providing bluetooth proxy information to HA using HA's bluetooth backend. These can be:
  - ESPHome devices with the `bluetooth_proxy` component enabled. I like the D1-Mini32 boards because they're cheap and easy to deploy.
  - Shelly Plus or later devices with Bluetooth proxying enabled in the Shelly integration.
  - USB Bluetooth on your HA host. This is not ideal, since they do not timestamp the advertisement packets and finding a well-supported usb bluetooth adaptor is non-trivial. However they can be used for simple "Home/Not Home" tracking, and basic Area distance support is enabled currently.

- Some bluetooth BLE devices you want to track. Phones, smart watches, beacon tiles, thermometers etc.

- Bermuda! I strongly recommend installing Bermuda via HACS:
  [![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=agittins&repository=bermuda&category=Integration)

## Documentation and help

[The Wiki](https://github.com/agittins/bermuda/wiki/) is the primary and official source of information for setting up Bermuda.

[Discussions](https://github.com/agittins/bermuda/discussions/) contain both official and user-contributed guides, how-tos and general Q&A.

[HA Community Thread for Bermuda](https://community.home-assistant.io/t/bermuda-bluetooth-ble-room-presence-and-tracking-custom-integration/625780/1) contains a *wealth* of information from and for users of Bermuda, and is where many folk first ask for assistance in setting up.

## Screenshots

After installing, the integration should be visible in Settings, Devices & Services

![The integration, in Settings, Devices & Services](img/screenshots/integration.png)

Press the `CONFIGURE` button to see the configuration dialog. At the bottom is a field
where you can enter/list any bluetooth devices the system can see. Choosing devices
will add them to the configured devices list and creating sensor entities for them. See [How Do The Settings Work?](#how-do-the-settings-work) for more info.

![Bermuda integration configuration option flow](img/screenshots/configuration.png)

Choosing the device screen shows the current sensors and other info. Note that there are extra sensors in the "not shown" section that are disabled by default (the screenshot shows several of these enabled already). You can edit the properties of these to enable them for more detailed data on your device locations. This is primarily intended for troubleshooting or development, though.

![Screenshot of device information view](img/screenshots/deviceinfo.png)

The sensor information also includes attributes area name and id, relevant MAC addresses
etc.

![Bermuda sensor information](img/screenshots/sensor-info.png)

In Settings, People, you can define any Bermuda device to track home/away status
for any person/user.

![Assign a Bermuda sensor for Person tracking](img/screenshots/person-tracker.png)

## Trilateration (experimental)

Bermuda can estimate a rough x/y position for each tracked device from its
distances to scanners whose positions you have entered. It is off by default,
and when it is off nothing else in Bermuda changes.

**Be realistic about what you get.** BLE distances are noisy, so expect the
estimate to be off by **roughly 2-3 metres** (sometimes more), even after
calibration and even for a device that isn't moving. It is a *rough dot on a
floorplan*. It is **not** better room tracking: your Area and Floor sensors
still come from the usual nearest-scanner logic, and position never changes
them.

### What you need

- At least **3 placed scanners on each floor** you want positions on, and
  more is better. Floors with fewer get no fix (status `insufficient_anchors`).
- Scanners **spread out** around the floor, not all along one wall or in a
  line (a line gives status `collinear` and a much worse accuracy).
- Your Areas assigned to Floors in HA, if you have more than one floor.
- **Calibrate first**: set the global reference power and attenuation, then the
  per-scanner RSSI offsets (the Calibration steps in Bermuda's options, or the
  `bermuda.calibration_*` actions described in [calibration.md](docs/calibration.md),
  which fit them from a few measured spots). Bad distances make a bad position,
  however many scanners you have.

### Entering scanner positions

In Bermuda's options choose **Trilateration: scanner positions**, tick
**Enable trilateration**, and give each scanner an `x` and a `y` in metres:

```yaml
Kitchen Proxy:
  x: 9.5
  y: 6
Lounge Proxy:
  x: 2
  y: 4.5
Garage Proxy: null   # not placed
```

- Use **one coordinate frame for the whole home**. Pick an origin corner that
  all floors share (say the north-west corner of the house, at every level),
  with x and y pointing the same way on every floor. There is no z: each floor
  is solved on its own, using only the scanners on the floor of the device's
  current Area.
- If the top-left corner of your floorplan image is the origin, with x to the
  right and y down the image, the card examples below become simple scaling.
- Submit shows a preview (and warns about floors with fewer than 3 scanners);
  tick Save and Close to save.

Because a device's floor comes from its Area, a wrong floor (typically near
the stairs, or straight above a scanner on the floor below) gives a
wrong-floor fix or no fix. The **Floor vote (experimental)** option in Global
settings helps here: it chooses the floor from how well each floor's *group*
of scanners hears the device, rather than from the single nearest scanner.

### The Position sensor

Each tracked device gets a **Position** sensor, **disabled by default**.
Enable it on the devices you want on a map.

- The **state** is the estimated accuracy in metres (to 0.5 m). It is
  `unknown` when there is no usable fix.
- The **attributes** are `x` and `y` (metres, to 0.1 m), `floor_id`,
  `floor_name`, `anchors` (how many scanners were used), `method`
  (`centroid` or `lsq`) and `status`: `ok`, `collinear`, `insufficient_anchors`,
  `not_converged` or `stale` (no fresh fix for 30 seconds). `x` and `y` are
  only set for `ok` and `collinear`.

### Putting it on a floorplan

To turn metres into a spot on an image, scale by the real size the image
covers. For an image showing an area 14 m wide and 10 m tall, with the origin
at its top-left corner: `left = x / 14 * 100 %` and `top = y / 10 * 100 %`.
(If the origin is elsewhere, subtract the metre value at the image's left or
top edge first.)

The two examples below are starting points rather than tested recipes: both
cards change their syntax between versions, so check their docs if a snippet
doesn't work for you.

**picture-elements + [card-mod](https://github.com/thomasloven/lovelace-card-mod):**

```yaml
type: picture-elements
image: /local/floorplan/first_floor.png
elements:
  - type: state-icon
    entity: sensor.my_phone_position
    icon: mdi:cellphone
    style:
      transform: translate(-50%, -50%)
    card_mod:
      style: |
        {% set e = 'sensor.my_phone_position' %}
        {% set x = state_attr(e, 'x') %}
        {% set y = state_attr(e, 'y') %}
        :host {
        {% if x is number and y is number and state_attr(e, 'floor_id') == 'first_floor' %}
          left: {{ (x / 14 * 100) | round(1) }}% !important;
          top: {{ (y / 10 * 100) | round(1) }}% !important;
        {% else %}
          display: none;
        {% endif %}
        }
```

**[ha-floorplan](https://github.com/ExperienceLovelace/ha-floorplan):** draw
the SVG in centimetres (1 unit = 1 cm, origin at the same corner) with a
`<circle id="my-phone-dot" r="25"/>`, then move it with a rule (ha-floorplan
templates are JavaScript; check its docs for your version):

```yaml
rules:
  - entity: sensor.my_phone_position
    element: my-phone-dot
    state_action:
      action: call-service
      service: floorplan.attribute_set
      service_data:
        attributes:
          cx: "${ entity.attributes.x == null ? -1000 : entity.attributes.x * 100 }"
          cy: "${ entity.attributes.y == null ? -1000 : entity.attributes.y * 100 }"
```

### Room shapes and the Position area sensor

The Area sensor can only ever name a room that has a scanner in it. If you
draw your rooms' outlines, Bermuda can also say which room the *position* is
in, so rooms **without** a scanner (a foyer, a closet, a bathroom, the porch)
become reachable. This is a **separate Position area sensor** per device
(disabled by default, and only created while trilateration is on and at least
one room has a shape). It never changes the Area or Floor sensors.

**Measuring.** Use the same coordinates (metres, same origin, same x and y
directions) as your scanner positions. Walk around each room and write down
its corners in order, clockwise or anticlockwise. Measuring inside the walls
is fine: a position within 30 cm of a room still counts as in it. Rooms may
touch but should not overlap. L-shaped and other non-rectangular rooms are
fine; rooms with holes are not supported (draw the parts as separate rooms).

**Entering.** In Bermuda's options choose **Room shapes (Position area)**,
pick an area (the list shows which have a shape and which have no scanner),
and type its corners as `x,y` pairs separated by `;`, for example:

```text
0,0; 4.2,0; 4.2,3.5; 0,3.5
```

The floor is the area's floor unless you choose another; if you later move
the area to another floor in Home Assistant, its shape moves with it (a floor
you chose yourself stays). You can edit several rooms before ticking **Save
and Close**; only the rooms you edit change, and saving a room with no corners
deletes its shape. The preview lists every floor's areas with and without
shapes, and warns about overlapping rooms. A shape whose area you have since
deleted is not used; it stays in the list, marked "deleted area", so you can
clear it.

**What the sensor shows.** The **state** is the area's name, or `unknown`
when there is no current position or it is outside every drawn room. The
attributes are `area_id`, `floor_id` and `confidence` (0-1): the share of the
position's accuracy circle that falls inside that room. Because the whole
accuracy circle is used, a small room such as a closet is only chosen once the
position is accurate enough to tell it from the room next door. The room only
changes when the new room clearly wins, or keeps winning for three updates,
so it does not flicker at a doorway. Draw the rooms around a scannerless room
too: otherwise anything near it can only be "in it" or "nowhere".

To see how well it works in your home, record marked spots with an `area` (see
[the marked-spot walkthrough](docs/trilateration-walkthrough.md)); the
evaluation script then reports the position's room against the Area sensor,
separately for rooms with and without a scanner.

### Privacy and history

The HA recorder **never stores the coordinates**: `x`, `y` and `anchors` are
excluded from recording, so your database does not fill up with a trail of
where everyone walked. The accuracy state and the other attributes are
recorded as for any sensor; to keep the Position sensors out of the database
entirely:

```yaml
recorder:
  exclude:
    entity_globs:
      - sensor.*_position
```

Keeping a history of positions is a separate, opt-in option: **Position
history** in Bermuda's options. It is off by default, records only the devices
you choose, and writes to its own SQLite file or to an InfluxDB server, never
to the HA recorder. To measure how accurate the estimates are in your home,
see [the marked-spot walkthrough](docs/trilateration-walkthrough.md).

### On HA's map (latitude/longitude, experimental)

If you'd rather see the dot on Home Assistant's own map than on a floorplan,
open Bermuda's options, choose **Map output (latitude/longitude)** and tick
**Enable map output** (trilateration must be on too). Each tracked device then
gets a separate **Map position** tracker (`device_tracker.<device>_map_position`),
**disabled by default**: enable it on the devices you want on the map. The
usual Bermuda tracker is not changed and still has no coordinates.

Tell Bermuda where your floorplan sits on the globe:

- **Anchor latitude/longitude**: where your scanner positions' origin (0, 0)
  is, for example the house corner you measured from. In most map apps you can
  right-click or long-press a spot to copy its coordinates. Leave both empty to
  use Home Assistant's home location (fine if that is close to your origin).
- **Rotation**: the compass direction the *top* of your floorplan faces, in
  degrees clockwise from north (0 north, 90 east, 180 south, 270 west). Lay a
  satellite view beside your plan and turn it until the walls line up, or read
  the compass direction of one long wall off the map.
- **y grows down the floorplan**: ticked (the default) if y increases towards
  the bottom of the plan, like the image-style frame suggested above; unticked
  if y increases upwards.
- **Scale**: metres per unit of your scanner positions (leave at 1 for metres).

A quick check: stand at the origin, then walk a few metres along your x axis,
and see that the dot moves the same way on the map.

The tracker's state is `home`, another zone's name, or `not_home`, worked out
by HA from the coordinates. With no usable fix (too few scanners, or no fresh
fix for 30 seconds) it has no coordinates and its state is `unknown`: it does
*not* keep showing the last position, because a device that has left the house
simply stops being heard. As for the Position sensor, the recorder never stores
its `latitude`, `longitude` or `gps_accuracy`, so the map card cannot draw a
trail of past positions for it.
The anchor is your home's GPS position, so Bermuda's diagnostics download and
redacted `dump_devices` output mask it (and the scanner positions).

> [!WARNING]
> **Do not attach a Map position tracker to a Person** unless you understand
> the zone implications. A GPS-style tracker that reports coordinates inside
> the home zone changes how HA works out the person's state and the zone's
> person count; Bermuda's own tracker avoids this on purpose (see
> [#761](https://github.com/agittins/bermuda/issues/761)). Keep using the usual
> Bermuda tracker for presence, and use Map position only for display.

Show it with a [map card](https://www.home-assistant.io/dashboards/map/) that
lists the entities explicitly, so only the devices you chose appear:

```yaml
type: map
entities:
  - device_tracker.my_phone_map_position
default_zoom: 20
```

## FAQ

See [The FAQ](https://github.com/agittins/bermuda/wiki/FAQ) in the Wiki!

## Hacking tips

Wanna improve this? Awesome! Bear in mind this is my first ever HA
integration, and I'm much more greybeard sysadmin than programmer, so ~~if~~where
I'm doing stupid things I really would welcome some improvements!

You can start by using the service `bermuda.dump_devices` to examine the
internal state.

### Using `bermuda.dump_devices` service

Just calling the service `bermuda.dump_devices` will give you a full dump of the internal
data structures that bermuda uses to track and calculate its state. This can be helpful
for working out what's going on and troubleshooting, or to use if you have a very custom
need that you can solve with template sensors etc.

If called with no parameters, the service will return all data. parameters are available
which let you limit or reformat the resulting data to make it easier to work with. In particular
the `addresses` parameter is helpful to only return data relevant for one or more MAC addresses
(or iBeacon UUIDs).
See the information on parameters in the `Services` page in Home Assistant, under `Developer Tools`.

Important: If you decide to use the results of this call for your own templates etc, bear in mind that
the format might change in any release, and won't necessarily be considered a "breaking change".
This is beacuse the structure is used internally, rather than being a published API. That said, efforts will be made
to indicate in the release notes if fields in the structure are renamed or moved, but not for adding new
items.

## Prior Art

The `bluetooth_tracker` and `ble_tracker` integrations are only built to give a "home/not home"
determination, and don't do "Area" based location. (nb: "Zones" are places outside the
home, while "Areas" are rooms/areas inside the home). I wanted to be free to experiment with
this in ways that might not suit core, but hopefully at least some of this could find
a home in the core codebase one day.

The "monitor" script uses standalone Pi's to gather bluetooth data and then pumps it into
MQTT. It doesn't use the `bluetooth_proxy` capabilities which I feel are the future of
home bluetooth networking (well, it is for my home, anyway!).

ESPresense looks cool, but I don't want to dedicate my nodes to non-esphome use, and again
it doesn't leverage the bluetooth proxy features now in HA. I am probably reinventing
a fair amount of ESPresense's wheel.

## Installation

You can install Bermuda by opening HACS on your Home Assistant instance and searching for "Bermuda".
Alternatively you can click the button below to be automatically redirected.

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=agittins&repository=bermuda&category=Integration)

You should now be able to add the `Bermuda BLE Trilateration` integration. Once you have done that,
you need to restart Home Assistant, then in `Settings`, `Devices & Services` choose `Add Integration`
and search for `Bermuda BLE Trilateration`. It's possible that it will autodetect for you just by
noticing nearby bluetooth devices.

Once the integration is added, you need to set up your devices by clicking `Configure` in `Devices and Services`,
`Bermuda BLE Trilateration`.

In the `Configuration` dialog, you can choose which bluetooth devices you would like the integration to track.

You can manually install Bermuda by doing the following:

1. Using the tool of choice open the directory (folder) for your HA configuration (where you find `configuration.yaml`).
2. If you do not have a `custom_components` directory (folder) there, you need to create it.
3. In the `custom_components` directory (folder) create a new folder called `bermuda`.
4. Download _all_ the files from the `custom_components/bermuda/` directory (folder) in this repository.
5. Place the files you downloaded in the new directory (folder) you created.
6. Restart Home Assistant
7. In the HA UI go to "Configuration" -> "Integrations" click "+" and search for "Bermuda BLE Trilateration"

<!---->

## Contributions are welcome!

If you want to contribute to this please read the [Contribution guidelines](CONTRIBUTING.md)

## Credits

This project was generated from [@oncleben31](https://github.com/oncleben31)'s [Home Assistant Custom Component Cookiecutter](https://github.com/oncleben31/cookiecutter-homeassistant-custom-component) template.

Code template was mainly taken from [@Ludeeus](https://github.com/ludeeus)'s [integration_blueprint][integration_blueprint] template
[Cookiecutter User Guide](https://cookiecutter-homeassistant-custom-component.readthedocs.io/en/stable/quickstart.html)\*\*

---

[integration_blueprint]: https://github.com/custom-components/integration_blueprint

[black]: https://github.com/psf/black
[black-shield]: https://img.shields.io/badge/code%20style-black-000000.svg?style=for-the-badge

[buymecoffee]: https://www.buymeacoffee.com/AshleyGittins
[buymecoffeebadge]: https://img.shields.io/badge/buy%20me%20a%20coffee-Caffeinate-green.svg?style=for-the-badge

[commits-shield]: https://img.shields.io/github/commit-activity/y/agittins/bermuda.svg?style=for-the-badge
[commits]: https://github.com/agittins/bermuda/commits/main

[hacs]: https://hacs.xyz
[hacsbadge]: https://img.shields.io/badge/HACS-Default-green.svg?style=for-the-badge

[haminver]: https://github.com/agittins/bermuda/commits/main/hacs.json
[haminverbadge]: https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fgithub.com%2Fagittins%2Fbermuda%2Fraw%2Fmain%2Fhacs.json&query=%24.homeassistant&style=for-the-badge&logo=homeassistant&logoColor=%2311BDF2&label=Minimum%20HA%20Version

[discord]: https://discord.gg/Qa5fW2R
[discord-shield]: https://img.shields.io/discord/330944238910963714.svg?style=for-the-badge

[exampleimg]: example.png
[forum-shield]: https://img.shields.io/badge/community-forum-brightgreen.svg?style=for-the-badge
[forum]: https://community.home-assistant.io/

[license-shield]: https://img.shields.io/github/license/agittins/bermuda.svg?style=for-the-badge
[maintenance-shield]: https://img.shields.io/badge/maintainer-%40agittins-blue.svg?style=for-the-badge

[patreon]: https://patreon.com/AshGittins
[patreonbadge]: https://img.shields.io/badge/Patreon-Sponsor-green?style=for-the-badge

[pre-commit]: https://github.com/pre-commit/pre-commit
[pre-commit-shield]: https://img.shields.io/badge/pre--commit-enabled-brightgreen?style=for-the-badge

[sponsorsbadge]: https://img.shields.io/github/sponsors/agittins?style=for-the-badge&label=GitHub%20Sponsors&color=green
[sponsors]: https://github.com/sponsors/agittins

[releases-shield]: https://img.shields.io/github/release/agittins/bermuda.svg?style=for-the-badge
[releases]: https://github.com/agittins/bermuda/releases
[user_profile]: https://github.com/agittins
