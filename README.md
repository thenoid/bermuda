![Bermuda Logo](img/logo@2x.png)

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=agittins&repository=bermuda&category=Integration)

# Bermuda BLE Trilateration

- Track bluetooth devices by Area (Room) in [Home Assistant](https://home-assistant.io/), using [ESPHome](https://esphome.io/) [Bluetooth Proxies](https://esphome.io/components/bluetooth_proxy.html) and Shelly Gen2 or later devices.

- Experimental and opt-in (off by default): estimate a rough x/y position for each device from scanners whose positions you enter, for a dot on a floorplan or on HA's map. Expect errors of a few metres. See [Position (trilateration)](#position-trilateration).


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

## Position (trilateration)

> [!NOTE]
> **Experimental and opt-in.** Everything in this section is off by default.
> With it off there are no new entities and no extra work in the update loop,
> and the Area, Floor, Distance and device_tracker entities work as before.
> Three changes apply to everyone:
>
> - Saved RSSI offsets now follow a scanner whose address changes (see
>   [Scanner identity](#scanner-identity-addresses-that-change)).
> - Saving **Calibration 2: Scanner RSSI Offsets** keeps the offsets of
>   scanners that are offline, instead of dropping them. A bad (non-numeric)
>   value is now a form error, and a deleted or renamed row no longer breaks
>   the save: that scanner keeps its saved offset.
> - The per-scanner distance sensors (filtered and raw) now have their `area_id`,
>   `area_name`, `area_scanner_mac` and `area_scanner_name` attributes (they
>   were always missing before).
>
> The options menu also has the new (off) entries, and the diagnostics
> download and `bermuda.dump_devices` output have a few new keys, mostly
> empty while the features are off.

Bermuda can estimate a rough x/y position for each tracked device from its
distances to scanners whose positions you have entered. You can show it as a
dot on a floorplan, have Bermuda name the room the dot is in (including rooms
that have no scanner), show it on Home Assistant's map, and keep a history of
it to measure how accurate it is in your home.

**Be realistic about what you get.** BLE distances are noisy. Expect the dot
to be off by **about 2-3 m** typically and 5 m or more at times, even after
calibration and even for a device that is not moving. It is a *rough dot on a
floorplan*, not better room tracking: the Area and Floor sensors still come
from the usual nearest-scanner logic (or the optional floor vote below), and
the position never changes them.

The parts, in the order you would set them up:

1. [Turn it on and place your scanners](#turn-it-on-and-place-your-scanners), by hand or [from NeonPlan 3D](#using-a-neonplan-3d-floor-plan)
2. [Scanner identity](#scanner-identity-addresses-that-change) (nothing to do; how saved settings follow a scanner)
3. [The Position sensor](#the-position-sensor), and [putting it on a floorplan](#putting-it-on-a-floorplan)
4. [Floor vote](#floor-vote-optional) (optional)
5. [Calibration](#calibration) (strongly recommended)
6. [Room shapes and the Position area sensor](#room-shapes-and-the-position-area-sensor) (optional)
7. [Bermuda map (live view)](#bermuda-map-live-view) (optional)
8. [Map position tracker](#map-position-tracker-latitudelongitude) (optional)
9. [Position history](#position-history) (optional)
10. [Measuring accuracy](#measuring-accuracy-the-marked-spot-walkthrough) (the walkthrough and `scripts/trilat_eval.py`)

### Turn it on and place your scanners

**What you need:**

- At least **3 placed scanners on each floor** you want positions on; more is
  better. A floor with fewer gets no position (status `insufficient_anchors`).
- Scanners **spread out** around the floor, not all along one wall or in a
  line (a line gives status `collinear` and a much worse accuracy).
- Every scanner in an Area, and your Areas assigned to Floors if you have more
  than one floor.
- A tape or laser measure and a floor plan.

**Choose one coordinate frame, in metres, for the whole home.**

- Pick an origin that every floor shares, for example the north-west corner
  of the house at every level, with x and y pointing the same way on every
  floor.
- If the top-left corner of your floorplan image is the origin, with x to the
  right and y down the image, the floorplan card examples below become simple
  scaling, and the map output's default (**y grows down the floorplan**) fits.
- There is no z (height). Each floor is solved on its own, in the same x/y
  frame, using only the placed scanners on the floor of the device's current
  Area. A scanner whose Area has no Floor is only used for devices whose Area
  has no Floor either (an outbuilding or outdoor area, say). In a home with no
  Floors at all, every placed scanner is used.

**Enter the positions.** If you already use [NeonPlan 3D](#using-a-neonplan-3d-floor-plan),
you can import the positions and room outlines together. To enter positions
by hand, in **Settings > Devices & services > Bermuda >
Configure**, choose **Trilateration: scanner positions**, tick **Enable
trilateration**, and give each scanner an `x` and a `y` in metres, one row per
scanner by name:

```yaml
Kitchen Proxy:
  x: 9.5
  y: 6
Lounge Proxy:
  x: 2
  y: 4.5
Annex Proxy: null   # not placed
```

Submit shows a preview (placed scanners per floor, with a warning for floors
with fewer than 3); tick **Save and Close** and Submit to save. Saving
reloads Bermuda. Scanners that are offline when you save keep their saved
positions, and setting a row to `null` removes that scanner's position.

Because the floor comes from the device's Area, a wrong Area (typically near
the stairs, or straight above a scanner on the floor below) gives a
wrong-floor position or none. The [floor vote](#floor-vote-optional) helps
with that.

### Scanner identity: addresses that change

Scanner positions and per-scanner RSSI offsets are saved by the scanner's
address, together with the scanner's `unique_id`. Some scanners change address:
since ESPHome 2025.3, proxies report their Bluetooth MAC instead of their WiFi
MAC. When a saved address no longer matches any scanner, Bermuda matches the
saved entry by the scanner's `unique_id` (and its known Bluetooth and WiFi
MACs) instead, so the position and the offset follow the physical scanner.
There is nothing to configure. Entries for scanners that are offline are kept,
not deleted, and editing offsets or positions never drops them.

This applies to RSSI offsets whether or not trilateration is on. If one of
your proxies changed address before this version, the offset you saved under
its old address was being ignored, and now applies again, which changes that
scanner's distances. Bermuda logs this once at INFO level for each such
scanner; re-save the offsets (**Calibration 2: Scanner RSSI Offsets**) to store
them under the current address.

### The Position sensor

While trilateration is enabled, each tracked device gets a **Position**
sensor (for example `sensor.my_phone_position`), **disabled by default**.
Enable it on the devices you want on a floorplan.

Bermuda works out positions for devices with an enabled Position sensor,
Position area sensor or map position tracker, devices selected on an open
[Bermuda map](#bermuda-map-live-view), and devices chosen for
[position history](#position-history) while it is on.
So turning trilateration on costs nothing for the devices you leave alone,
and their positions are not in `bermuda.dump_devices` either.

- The **state** is the estimated accuracy in metres (to the nearest 0.5 m), or
  `unknown` when there is no usable position.
- The **attributes** are:
  - `x` and `y`: the position in metres, to 0.1 m, in your frame;
  - `floor_id` and `floor_name`: the floor whose scanners gave the position;
  - `anchors`: how many scanners were used;
  - `method`: `centroid` (the default weighted centroid) or `lsq` (a
    least-squares refinement, tried only with 4 or more well-spread scanners
    and kept only when it fits the distances at least as well);
  - `status`: `ok`, `collinear`, `insufficient_anchors`, `not_converged`, or
    `stale` (no fresh position for 30 seconds).

  `x` and `y` are only set while the status is `ok` or `collinear`.
- The dot is lightly smoothed. It is published at once when it moves by more
  than 0.5 m (or half the accuracy, if that is larger) or when its status or
  floor changes; smaller changes are published at most once per **Update
  Interval** (in **Global Options**).

**Not recorded.** Home Assistant's recorder never stores `x`, `y` or
`anchors`, so your database does not fill up with a trail of where everyone
walked. The accuracy state and the other attributes are recorded as for any
sensor; to keep the Position sensors out of the database entirely:

```yaml
recorder:
  exclude:
    entity_globs:
      - sensor.*_position
```

To keep a trail on purpose, use [Position history](#position-history), which
writes to its own file or InfluxDB, never to the recorder.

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

### Floor vote (optional)

Normally a device's Area, and so its Floor, is simply that of the nearest
scanner. One scanner straight through the floor below can then beat the
several scanners in the room the device is really in. **Floor vote
(experimental)** in **Global Options** (off by default) changes that:

- Bermuda first scores each floor by its nearest few heard scanners together
  (the nearest 3, weighted towards the nearest). Two floors are compared on as
  many scanners as the smaller one has, so a floor with only one or two
  scanners (an annex, a shed) is neither penalised nor favoured for its size.
- It starts from the floor of the nearest scanner (or the current floor) and
  only moves to another floor when that floor scores clearly better (by 10 %)
  and no floor scores clearly better than it, and, once it has a floor, only
  after 3 updates in a row, so it does not flap on the stairs (or go round in
  circles between floors of different sizes).
- It then picks the Area among that floor's scanners as usual.

Unlike the rest of this section, the floor vote **does** change the Area and
Floor sensors (that is its purpose), so try it and compare. It needs your
Areas assigned to Floors and has no effect otherwise. The per-floor scores at
the last floor change are in the `floor_vote` attribute of each device's
**Area Switch Diagnostic** sensor; the live scores are in the
`bermuda.dump_devices` output.

### Calibration

Good distances matter more than anything else here: in simulations,
calibration made more difference to accuracy than any solver setting. Three
settings turn signal strength into distance:

- the **reference power** (the RSSI 1 m from the device: a global value, and
  each device's **Calibration Ref Power at 1m** number, where 0 means use the
  global value);
- the **attenuation** (how fast the signal fades, for the whole home;
  default 3);
- a per-scanner **RSSI offset** (some scanners simply hear everything a few
  dB louder or quieter).

You can set them all by hand (**Calibration 1: Global** and **Calibration 2:
Scanner RSSI Offsets** in Bermuda's options, and the per-device number), but
with more than a few scanners the **calibration helper** is far easier for
the last two: you stand with your phone at a few measured spots, and Bermuda
fits the attenuation and every placed scanner's offset to what it heard. It
does not fit the reference power.

- `bermuda.calibration_capture` records one spot (`device`, `x`, `y`,
  `floor`, `duration_s`, default 60 s). Spots are saved and survive restarts.
- `bermuda.calibration_solve` shows what it would change and how much the
  position error of your spots would improve (including a cross-validated
  estimate); call it again with `apply: true` to save the new values.
- `bermuda.calibration_status` lists the saved spots; `bermuda.calibration_clear`
  deletes one (`capture_id`) or all of them.

These actions need an administrator (scripts and automations can always use
them). The helper fits the attenuation and the offsets only; it keeps each
device's reference power as it is. Step-by-step instructions, scripts and how
to read the results are in [docs/calibration.md](docs/calibration.md).

### Room shapes and the Position area sensor

The Area sensor can only ever name a room that has a scanner in it. If you
draw your rooms' outlines, Bermuda can also say which room the *position* is
in, so rooms **without** a scanner (a hallway, a closet, a bathroom, the
porch) become reachable. This is a **separate Position area sensor** per
device (for example `sensor.my_phone_position_area`), disabled by default and
only created while trilateration is on and at least one room has a shape. It
never changes the Area or Floor sensors.

**Measuring.** Use the same frame as your scanner positions (metres, same
origin, same x and y directions). Walk around each room and write down its
corners in order, clockwise or anticlockwise. Measuring inside the walls is
fine: a position within 30 cm outside a room still counts as in it. Rooms may
touch but should not overlap. L-shaped and other non-rectangular rooms are
fine; rooms with holes are not supported (draw the parts as separate rooms).

**Entering.** In Bermuda's options choose **Room shapes (Position area)**,
pick an area (the list shows which have a shape and which have no scanner),
and type its corners as `x,y` pairs separated by `;` (or one per line), for
example:

```text
0,0; 4.2,0; 4.2,3.5; 0,3.5
```

- The floor is the area's floor unless you choose another. If you later move
  the area to another floor in Home Assistant, its shape moves with it (a
  floor you chose yourself stays).
- You can edit several rooms before ticking **Save and Close**; only the rooms
  you edit change, and saving a room with no corners deletes its shape.
- The preview lists every floor's areas with and without shapes, and warns
  about overlapping rooms.
- A shape whose area you have since deleted is not used; it stays in the list,
  marked "deleted area", so you can clear it.

**What the sensor shows.** The **state** is the area's name, or `unknown`
when there is no current position or it is outside every drawn room. The
attributes are `area_id`, `floor_id` and `confidence` (0-1): the share of the
position's accuracy circle that falls inside that room. Because the whole
accuracy circle is used, a small room such as a closet is only chosen once the
position is accurate enough to tell it from the room next door. The room only
changes when the new room clearly wins, or keeps winning for 3 updates, so it
does not flicker at a doorway. Draw the rooms around a scannerless room too:
otherwise anything near it can only be "in it" or "nowhere".

### Using a NeonPlan 3D floor plan

If you use [NeonPlan 3D](https://github.com/Mastershort/neonplan3d) in the same
Home Assistant installation, Bermuda can read your scanner positions and
room shapes from one of its plans. **Manual** is the default. Bermuda only
reads NeonPlan's files and saves the merged layout in its own options.

1. In NeonPlan, link each floor to its Home Assistant floor. Bermuda uses
   that link to check scanner pins, even if the floors have different names.
   If the link is missing or points to a deleted floor, Bermuda compares
   the NeonPlan floor name with the Home Assistant floor name and aliases.
2. In each room's settings in NeonPlan, link the room to its Home Assistant
   area. Assign the area to a floor in Home Assistant. The room follows
   that area if you move it to another floor. Named outdoor areas with an
   area link work too. Bermuda accepts up to **100 corners per outline**.
   If the preview reports too many corners, simplify the outline in NeonPlan.
3. For each Bluetooth proxy, place **one entity belonging to that proxy** at
   its location in NeonPlan. Use an entity pin or link the entity to a
   furniture item at that spot. The proxy's area in Home Assistant
   determines its floor. NeonPlan's `x` and `z` become Bermuda's `x` and
   `y` in metres, right and down, with one origin for all floors.
4. Open **Settings > Devices & services > Bermuda > Configure > Layout source**.
   Select **NeonPlan 3D** and the plan. Submit with **Save and Close** unticked
   to preview how many rooms matched and how many scanners were placed. Check
   the list for missing links, duplicate pins, floor mismatches, removals and
   entries kept from the manual editors. Tick **Save and Close** and submit to apply.
5. To estimate positions, turn on **Enable trilateration** under
   **Trilateration: scanner positions**. The layout source doesn't turn it on
   for you. Enable the Position or Position area sensors you want to use.

**Which edits stick?** Bermuda remembers which scanner positions and room
shapes NeonPlan supplies. Edit those in NeonPlan. Sync leaves your other
manual positions and shapes alone.

- If you delete a room or unlink its area, the next sync removes its shape.
  Relinking a room to another area removes the old area's shape and adds
  the new one. If a linked outline is invalid or its Home Assistant area
  is missing or has no floor, Bermuda keeps the last usable shape.
- Removing a pin removes that scanner's position on the next sync. An
  offline proxy keeps its position until Bermuda sees it again and can
  check whether it's still pinned.
- Switching back to **Manual** stops syncing and keeps the current layout
  as manual rows.

Bermuda reads the plan at startup. Every minute it checks for changes to
the plan and to area and scanner assignments in Home Assistant. If you
fix an area assignment, you don't need to save the plan again.
Changes take effect without reloading Bermuda. If the plan is missing or
unreadable, the last saved layout stays in use. To refresh immediately,
run **Bermuda: Sync layout** (`bermuda.sync_layout`) as an administrator in
**Developer tools > Actions**. Scripts and automations can run the action
without a response variable. The optional response lists counts and problems
without coordinates.

### Bermuda map (live view)

**Bermuda map** is a read-only floor plan for Home Assistant administrators.
It is off by default. In **Settings > Devices & services > Bermuda > Configure >
Trilateration: scanner positions**, tick **Enable trilateration** and
**Show Bermuda map in the sidebar**, then **Save and Close** and submit.
Open **Bermuda map** in the sidebar.

- Pick a floor to see its scanners and any room outlines. The map uses the
  [scanner positions](#turn-it-on-and-place-your-scanners) and
  [room shapes](#room-shapes-and-the-position-area-sensor) you edit in
  Bermuda options. Measure in metres with **x increasing to the right and
  y increasing down**. The **m / ft** switch changes the display units.
- Search **Devices** and tick up to 50 tracked devices. The browser remembers
  your choices. Each dot has an accuracy circle and a short fading trail.
  Select a dot or device name to see its coordinates, room when available,
  and the measured distances to the scanners used for that fix.
  A dot disappears when its position is unavailable or stale.
- On a phone, tap **Devices** to open the list. Drag to pan and pinch or
  scroll to zoom. **Fit to floor** restores the full view. **Refresh layout**
  reloads the floor plan and scanner status and keeps your zoom. A scanner
  is marked offline if Bermuda hasn't heard it in the last minute.
- Rooms and scanners with no floor, or on a floor that has since been deleted
  in Home Assistant, appear under an **Unassigned** tab.
- The open page follows changes, even before you tick a device: when a
  [NeonPlan sync](#using-a-neonplan-3d-floor-plan) updates the layout, or a
  drawn room's area moves to another floor, the plan redraws by itself and
  keeps your zoom, dots and trails. Saving Bermuda's options
  restarts the integration; the page shows **Reconnecting…** and picks up
  again when Bermuda is back (it keeps trying every 10 seconds). If you turn
  the map or trilateration off, it says the map is unavailable instead.

The open page asks Bermuda to calculate positions for your selected devices.
Closing it releases those requests. You can leave the Position entities, map
output and history disabled. Trails stay in memory in the page.

For development, run `node --test tests/frontend/*.test.mjs` from the repository root.
The [standalone preview](tests/frontend/preview.html) uses invented data.
Open the local file in Chrome with `--allow-file-access-from-files` for ES
modules, and append `?dark` to preview the dark theme or `?reload` to watch it reconnect.

### Map position tracker (latitude/longitude)

If you'd rather see the dot on Home Assistant's own map than on a floorplan,
open Bermuda's options, choose **Map output (latitude/longitude)** and tick
**Enable map output** (off by default; trilateration must be on too). Each
tracked device then gets a separate **Map position** tracker (for example
`device_tracker.my_phone_map_position`), **disabled by default**: enable it on
the devices you want on the map. The usual Bermuda tracker is not changed and
still has no coordinates.

> [!WARNING]
> **Do not attach a Map position tracker to a Person** unless you understand
> the zone implications. A GPS-style tracker that reports coordinates inside
> the home zone changes how HA works out the person's state and the zone's
> person count; Bermuda's own tracker avoids this on purpose (see
> [#761](https://github.com/agittins/bermuda/issues/761)). Keep using the usual
> Bermuda tracker for presence, and use Map position only for display.

Tell Bermuda where your floorplan sits on the globe:

- **Anchor latitude/longitude**: where your frame's origin (0, 0) is, for
  example the house corner you measured from. In most map apps you can
  right-click or long-press a spot to copy its coordinates. Leave both empty
  to use Home Assistant's home location (fine if that is close to your
  origin).
- **Rotation (degrees)**: the compass direction the *top* of your floorplan
  faces, clockwise from north (0 north, the default; 90 east; 180 south; 270
  west). Lay a satellite view beside your plan and turn it until the walls
  line up, or read the compass direction of one long wall off the map.
- **y grows down the floorplan**: ticked (the default) if y increases towards
  the bottom of the plan, like the image-style frame suggested above; unticked
  if y increases upwards.

There is no scale setting: scanner positions and room outlines are always in
metres, because the solver compares them with distances in metres.

A quick check: stand at the origin, then walk a few metres along your x axis,
and see that the dot moves the same way on the map.

The tracker's state is `home`, another zone's name, or `not_home`, worked out
by HA from the coordinates. With no usable position (too few scanners, or none
fresh for 30 seconds) it has no coordinates and its state is `unknown`: it does
*not* keep showing the last position, because a device that has left the
house simply stops being heard. As for the Position sensor, the recorder never
stores its `latitude`, `longitude` or `gps_accuracy`, so the map card cannot
draw a trail of past positions for it.

Show it with a [map card](https://www.home-assistant.io/dashboards/map/) that
lists the entities explicitly, so only the devices you chose appear:

```yaml
type: map
entities:
  - device_tracker.my_phone_map_position
default_zoom: 20
```

### Position history

**Position history** in Bermuda's options (default **Off**) keeps a history of
the estimated positions of the devices you choose, together with the raw
distance to every scanner, so you can measure accuracy or chart it. It never
writes to the HA recorder, and it needs trilateration to be set up.

- **Position history**: **Off**, **SQLite file** or **InfluxDB**. Changing it
  reloads Bermuda.
- **Devices to record**: empty by default, and **nothing is recorded until
  you pick devices** (markers, below, are still written). Pick only the few
  you want to test: each device adds roughly 2-90 MB per day, depending on
  how much it moves and how many scanners hear it.
- Each chosen device is recorded at most every 2 s and at least every 30 s
  while it is heard (a move under 0.5 m with nothing else changed is
  skipped), with the position, its status, the device's Area, and per scanner
  the distance, its age and the raw RSSI. The scanner positions are recorded
  too.

**SQLite file** (the easier choice, and the one the evaluation script reads)
writes to `<your HA config folder>/bermuda/position_history.sqlite`, in
batches, off the event loop. **Keep history for** (default 7 days) deletes
older rows every hour, and **Maximum file size** (default 256 MB, at most 10240 MB) deletes the
oldest rows once the file reaches it (you will see a warning in the log).
Markers, the scanner layout and the room shapes are never deleted.

**The SQLite file and backups.** The file is
`<your HA config folder>/bermuda/position_history.sqlite` (with
`position_history.sqlite-wal` next to it while Home Assistant runs). It holds
where your chosen devices were, second by second, and your home's layout, so
treat it as private.

- It is in your config folder, so **every Home Assistant backup includes it**,
  up to its **Maximum file size** (default 256 MB). Bermuda pauses its writes
  and folds the WAL into the main file while a backup runs, so the copy is
  consistent; samples recorded meanwhile are written once it is done.
- Switching **Position history** to **Off** (or to InfluxDB) **keeps the
  file**. To delete it, switch history off first, then delete
  `bermuda/position_history.sqlite` and any `position_history.sqlite-wal` and
  `-shm` files next to it (for example with the File editor or Samba add-on,
  or `rm /config/bermuda/position_history.sqlite*` in a terminal).
- **Removing the Bermuda integration deletes the file** (and its `-wal` and
  `-shm` files). Nothing else in the `bermuda` folder is touched, so a copy
  you made there for the walkthrough stays.

**InfluxDB** (2.x, or 3.x through its v2 write API) writes to a server you
already run, for example for Grafana. Fill in the **InfluxDB URL** (for
example `http://192.168.1.10:8086`), **organisation** (required: InfluxDB 2.x
needs it for every write; InfluxDB 3 ignores it, so any value will do),
**bucket** (it must already exist) and an **API token** with write access to
the bucket. Untick **Verify SSL certificate** only for an `https` server with
a self-signed certificate.

- When you Submit, Bermuda checks the settings by writing one `bermuda_check`
  point and tells you if the server can't be reached, the token is refused,
  the bucket doesn't exist or the write is refused (with InfluxDB's own
  message). Nothing is saved until the check passes.
- Bermuda never follows a redirect. If the URL redirects (for example
  `http://` to `https://`, or to a login proxy's sign-in page), the check
  tells you where it points so you can enter the final address instead. A URL
  with a user name or password in it is refused: the token is the only
  credential.
- The token is never shown again after you save it; leave the field empty to
  keep it, or tick **Remove the saved token**. Choosing **Off** also deletes
  it. The saved token is only kept while the URL points to the same server
  (scheme, host and port): point it at another server and you need to enter
  that server's token. To clear the URL, organisation or bucket, empty the
  field and submit. Diagnostics never include the token, URL, organisation or
  bucket.
- The data lands in four measurements: `bermuda_position` (the dot),
  `bermuda_range` (the distance to each scanner), `bermuda_marker` (your
  markers) and `bermuda_scanner` (where the scanners are, written as a whole
  snapshot each time the layout changes). Room shapes, and the moment every
  scanner position is removed, are only kept in the SQLite file.

**Markers.** The `bermuda.record_marker` action writes a ground-truth marker
("I am standing at this spot now") into the history: `label`, and optionally
`x` and `y`, `floor`, `area`, `device`, `note` and `duration_s`. `floor`,
`area` and `device` take an id or a name. Without `duration_s`, a marker lasts
until the next one. It fails with "Position history is off" when history is
off, needs an administrator (scripts and automations can always use it), and
answers within a few seconds: if the history can't be written right then, the
marker is queued and written with the next flush (`status: queued`). The
[walkthrough](docs/trilateration-walkthrough.md) shows how to use it.

### Measuring accuracy: the marked-spot walkthrough

To see how good the positions are in *your* home, follow
[docs/trilateration-walkthrough.md](docs/trilateration-walkthrough.md). In
short: calibrate first, turn on Position history (SQLite file) for the device
you will carry, stand at about 10 measured spots per floor while recording a
marker at each, then run the evaluation script on a copy of the history file:

```sh
python3 scripts/trilat_eval.py walkthrough.sqlite --list
python3 scripts/trilat_eval.py walkthrough.sqlite --device "My Phone"
python3 scripts/trilat_eval.py walkthrough.sqlite --device "My Phone" --replay
```

`scripts/trilat_eval.py` needs only Python 3.11+ and its standard library (not
Home Assistant). It reports, per spot and overall, the median and 90th
percentile position error, how often the true spot was inside the reported
accuracy, how often the Area and floor were right and, with room shapes, how
often the position's room was right in rooms with and without a scanner.
`--replay` re-solves every recorded sample with other solver settings, so you
can compare them without walking again.

### Privacy notes

- The recorder never stores `x`, `y`, `anchors`, or the Map position
  tracker's coordinates (see above).
- Bermuda's diagnostics download contains no coordinates: device positions
  are left out, and the scanner positions, room shapes and map anchor (your
  home's GPS position) are masked, as well as addresses. `bermuda.dump_devices`
  with `redact: true` does the same; without it, it shows them.
- The position history file describes your home's layout and where your
  devices were, second by second. Don't post it publicly; share the
  evaluation script's summary instead.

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
