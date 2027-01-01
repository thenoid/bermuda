# Checking Bermuda's position estimates: the marked-spot walkthrough

This guide explains how to measure how accurate Bermuda's estimated positions
are in your own home. You stand at spots you have measured, tell Bermuda
where you are, and afterwards a script compares what Bermuda thought against
where you really were.

It takes about an hour per floor. You only need to do it once, then again
after a big change (new scanners, moved scanners, new calibration).

**Calibrate first.** Before this walkthrough, run the calibration helper
([calibration.md](calibration.md)): it tunes the attenuation and every
scanner's RSSI offset from a few measured spots, and in simulations it made
more difference to accuracy than any solver setting. This walkthrough then tells
you how good the calibrated positions are. You can reuse the same spots for
both.

> **Status:** the position history file and the evaluation script exist now.
> The option that turns history on and the **Bermuda "record marker"
> service** arrive in the next update. The service name and fields below are
> what is planned and may still change slightly.

---

## What you need

- Bermuda with trilateration set up: every scanner has an x/y position (in
  metres) in the trilateration options.
- Calibration done ([calibration.md](calibration.md)).
- The phone, watch or tag you want to test. Bermuda must be tracking it.
- A tape measure or laser measure, and your floor plan.
- Something to call a Home Assistant service from while you walk around. The
  HA app's Developer Tools work. A dashboard button, or a script per spot,
  is easier (see step 3).
- A computer with Python 3.11 or newer for the last step. Home Assistant's
  own container already has it.

## Step 1: choose and measure your spots

1. Pick about **10 spots per floor**. Mix them up:
   - a few right next to a scanner;
   - the middle of several rooms;
   - rooms with **no** scanner (hallways, bathrooms, closets);
   - a couple near stairs and near outside walls.
2. Measure each spot's **x** and **y** in metres, from the **same corner
   (origin)** you used for the scanner positions. x and y must point the same
   way as they do for the scanners.
3. Write them down in a table like this:

   | Label           | Floor        | x    | y    | Area (HA area id) |
   |-----------------|--------------|------|------|-------------------|
   | sofa            | first_floor  | 3.2  | 4.5  | living_room       |
   | kitchen island  | first_floor  | 9.0  | 7.1  | kitchen           |
   | foyer           | first_floor  | 6.0  | 0.8  | front_foyer       |

   - **Floor** is the HA floor id (Settings > Areas, labels & zones > Floors).
   - **Area** is the HA area id where that spot is, e.g. `living_room`. It is
     used to check whether Bermuda's Area sensor named the right room. You
     can also type the area name; "Living Room" matches `living_room`.

   Putting a piece of tape on the floor at each spot makes the walk quicker.

## Step 2: turn on position history

In Bermuda's options, set **Position history** to **SQLite file**, and
choose **only the devices you will test** (your phone, your watch). Bermuda
then writes the position of those devices, plus the raw distance to each
scanner, to:

```
<your HA config folder>/bermuda/position_history.sqlite
```

**How big it gets.** Each device adds roughly:

| The device...                  | 12 scanners in range | 36 scanners in range |
|--------------------------------|----------------------|----------------------|
| sits still (one row per 30 s)  | about 2 MB per day   | about 6 MB per day   |
| keeps moving (one row per 2 s) | about 30 MB per day  | about 90 MB per day  |

A couple of test devices for a week is well under 1 GB. Recording **every**
device is a different story: 200 devices can add several GB per day, so
don't do that.

Two safety limits keep the file in check:

- rows older than **7 days** are deleted automatically;
- if the file reaches **1 GB**, the oldest rows are deleted to make room (you
  will see a warning in the HA log). Your markers are never deleted.

Turn history off again when you are done if you don't need it.

## Step 3: walk the spots

For each spot:

1. Walk to the spot and hold the device the way you normally carry it (in a
   pocket, on your wrist...). Try not to stand between the device and most
   of the scanners any more than you normally would.
2. Call the **Bermuda "record marker"** service with that spot's details.
   It is planned to look like this:

   ```yaml
   action: bermuda.record_marker
   data:
     label: sofa
     floor_id: first_floor
     x: 3.2
     y: 4.5
     area_id: living_room
     duration: 90          # optional: seconds you will stand here
     device: my_phone      # optional: only needed if you test several devices at once
   ```

3. **Stand still for 90 seconds.** The first 10 seconds or so are ignored
   (Bermuda's smoothing needs a moment to catch up after you move).
4. Move on to the next spot and repeat.

Between spots you can record a marker with just a label, such as
`label: walking`, and no position or area. That tells the script "I was
moving here, don't score this".

A marker without a `duration` lasts until you record the next one, but
**never longer than 5 minutes** (so one forgotten marker can't count hours
of you being elsewhere). Two habits keep the results clean:

- give every spot a `duration`; or
- when you finish the last spot, record one more `label: walking` (or
  `label: done`) marker with no position.

**Tip:** make a Home Assistant script for each spot (one tap each in the app),
so you don't have to type numbers while walking around.

If Bermuda tracks several test devices, either carry them all and leave
`device` out, or do one device at a time and set `device` on each marker.

## Step 4: get a copy of the history file

You can run the script right on your Home Assistant machine, or copy the file
to your computer.

The file is in use while Home Assistant runs, so make a clean copy with
SQLite's backup function instead of a plain file copy. From a terminal
inside the HA container (for example `docker exec -it homeassistant bash`):

```sh
python3 -c "import sqlite3; sqlite3.connect('/config/bermuda/position_history.sqlite').backup(sqlite3.connect('/config/bermuda/walkthrough.sqlite'))"
```

Then copy `walkthrough.sqlite` to wherever you will run the script.

> **Privacy:** this file contains your home's layout and where your devices
> were, second by second. Don't post it publicly. Share the script's summary
> output instead.

## Step 5: run the evaluation

Get `scripts/trilat_eval.py` from the Bermuda repository (a `git clone` is
easiest, because `--replay` also needs
`custom_components/bermuda/trilateration.py` from the same checkout). It
needs nothing but Python.

List what is in the file:

```sh
python3 scripts/trilat_eval.py walkthrough.sqlite --list
```

Evaluate one device (use its name or its address from the list):

```sh
python3 scripts/trilat_eval.py walkthrough.sqlite --device "My Phone"
```

You get one row per spot, one per solver method, and an overall row:

| Column      | Meaning |
|-------------|---------|
| samples     | position updates recorded while you stood at the spot |
| fixes       | how many of those had a position |
| median m    | typical distance between Bermuda's dot and the real spot, in metres |
| p90 m       | 9 out of 10 dots were at least this close |
| in radius   | how often the real spot was inside the accuracy circle Bermuda reported. About 68% means the circle is honest; much less means Bermuda is over-confident |
| room ok     | how often Bermuda's Area sensor named the right room |
| floor ok    | how often Bermuda had the right floor |

Useful options:

- `--csv summary.csv` saves the table; `--samples-csv samples.csv` saves
  every scored update (handy for a spreadsheet).
- `--settle 20` ignores the first 20 s at each spot instead of 10 s.
- `--max-open 600` lets a marker without a duration last up to 10 minutes
  instead of 5 (`--max-open 0` removes the limit). If the script prints
  "cut off after 300 s", a marker had no duration and no next marker close
  behind it; check that this is what you meant.
- `--quiet-markers` shows only the per-method and overall rows.

**What good looks like** (a rough guide for a home with 3 or more scanners
per floor, after calibration): median around 2-3 m, p90 around 5 m, "in
radius" between 50% and 80%, and "room ok" about as good as you see day to
day from the Area sensor.

## Step 6 (optional): compare solver settings offline

Bermuda stores the raw distance to each scanner with every position, so the
script can re-calculate every position with different settings and score
those too, without walking around again:

```sh
python3 scripts/trilat_eval.py walkthrough.sqlite --device "My Phone" --replay
```

This adds two sets of rows:

- `replay-centroid`: the simple weighted-centroid method (Bermuda's default);
- `replay-lsq`: the least-squares (Levenberg-Marquardt) refinement. Where it
  can't be used (fewer than 4 scanners, or no improvement) it falls back to
  the centroid, which shows up as `method: centroid` rows inside `replay-lsq`.

Replayed rows show `-` under "room ok" and "floor ok". A replay only
recalculates the dot; it does not recalculate Bermuda's Area, so room
correctness is only meaningful for the `recorded` rows.

Replay options:

- `--n-att 2.5` tries a different attenuation (how fast signal fades with
  distance; Bermuda's default is 3).
- `--sigma0`, `--min-anchors`, `--v-max` tune the solver further.
- `--no-floor-gate` also uses scanners on other floors.
- `--range hist` (or `--range both`) recalculates from a second, smoother
  distance estimate per scanner, if your Bermuda version records it. The
  rows are named `replay-centroid-hist` and `replay-lsq-hist`.
- `--smooth` applies the same display smoothing Bermuda uses.
- `--layout scanners.json` uses different scanner positions than the ones
  stored in the file, e.g. to test whether a scanner was entered in the
  wrong place:

  ```json
  {"scanners": {"aa:bb:cc:dd:ee:01": {"x": 0.0, "y": 0.0, "floor_id": "first_floor"}}}
  ```

- `--trilat /path/to/trilateration.py` if the script is not inside a
  Bermuda checkout.

If you share results with the Bermuda developers, please include the overall
rows from both the normal run and `--replay`, how many scanners each floor
has, and whether you calibrated RSSI offsets first.
