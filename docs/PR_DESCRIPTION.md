# Experimental, opt-in trilateration: an estimated x/y position per device

> Draft upstream PR description. The work is on one branch but is meant to be
> split into smaller PRs; the suggested order is at the end.

## Summary

This adds an **experimental, opt-in** estimated position for each tracked
device. The user enters each scanner's x/y position in metres, and Bermuda
computes a rough x/y from the device's distances to the placed scanners on its
floor. The position is published as a disabled-by-default **Position** sensor
(state = accuracy in metres; `x`, `y`, `floor_id`, `floor_name`, `anchors`,
`method`, `status` as attributes), for floorplan cards.

Optional extras, each off by default and each built on the position:

- **Floor vote**: choose the floor from how well each floor's *group* of
  scanners hears the device, instead of the single nearest scanner.
- **Calibration helper**: actions that fit the attenuation and per-scanner RSSI
  offsets from RSSI captured at measured spots.
- **Room shapes**: per-area outlines, and a separate **Position area** sensor
  that can name rooms without a scanner.
- **Map position tracker**: a separate latitude/longitude `device_tracker` for
  HA's map, leaving the existing tracker untouched (#761).
- **Position history**: an SQLite file or InfluxDB, with a `record_marker`
  action and an offline evaluation script for measuring accuracy.
- **NeonPlan 3D layout source**: read the scanner positions and room shapes
  from a [NeonPlan 3D](https://github.com/Mastershort/neonplan3d) plan in the
  same HA install, read-only, instead of typing them in.
- **Bermuda map**: an admin-only, read-only sidebar panel that draws each
  floor's scanners, room shapes and the live position of chosen devices.

A few smaller changes affect every user (see [Behaviour changes](#behaviour-changes-for-existing-users)):
per-scanner RSSI offsets now follow a scanner whose address changes, the
Calibration 2 save no longer drops offsets of offline scanners, the
per-scanner distance sensors now carry their `area_id`, `area_name`,
`area_scanner_mac` and `area_scanner_name` attributes, and
`bermuda.dump_devices` gains a description and UI selectors (its
`configured_devices` form default now matches the code's `false`).

## Why

Users ask for "where in the room", and for a dot on a floorplan. Bermuda
already computes a distance from each scanner to each device, and the
original `trilateration.py` prototype on the old `agittins-trilat` branch
(scikit-learn/scipy, run as a script) showed the idea. This is a
dependency-free implementation that fits the existing update loop, and it is
honest about accuracy: it is a rough dot, not better room tracking.

Expected accuracy (simulations, to be confirmed by field data): about 2-2.5 m
median and about 5 m at the 90th percentile with 4 scanners on a floor, after
calibration, with a static bias of about 1.8 m that averaging does not remove.
In rooms that have a scanner, the room from the position is about as often
right as the existing nearest-scanner Area. The real gain is rooms with no
scanner, through room shapes.

## Opt-in, default off, and no change for existing users

- Every new option defaults to off or empty: `trilat_enabled` False,
  `scanner_positions` {}, `room_polygons` {}, `floor_vote` False,
  `history_backend` "off", `history_devices` [], `geo_enabled` False,
  `layout_source` "manual", `map_panel` False.
- With trilateration off, the position step does not run, no Position,
  Position area or Map position entities are created, and entities created
  earlier are removed from the registry when the option is turned off again.
  The Bermuda map panel is registered only while both `trilat_enabled` and
  `map_panel` are on. NeonPlan's files are synced (at setup, on the poll
  timer and by `bermuda.sync_layout`) only while `layout_source` is
  "neonplan". In manual mode they are read only when an administrator opens
  the Layout source options step: it lists NeonPlan's plans each time it is
  shown, and reads the chosen plan to preview it if NeonPlan is picked there
  (nothing is saved unless the step is saved with NeonPlan selected).
- The area race was extracted into `area_selection.py` as a pure refactor,
  pinned first by characterization tests
  (`tests/test_area_selection.py`), before the floor vote was added behind its
  option. With `floor_vote` off the race is the same code path as before.
- The existing device tracker (a `BaseScannerEntity`, see #761) is unchanged
  and still has no coordinates; the map output is a separate entity.
- The HA recorder never stores coordinates: `x`, `y` and `anchors` (Position
  sensor) and `latitude`, `longitude` and `gps_accuracy` (Map position) are
  `_unrecorded_attributes`. The Position sensor has no `state_class`.

## No new dependencies

`manifest.json` `requirements` stays `[]`. Everything is stdlib (`math`,
`sqlite3`, `dataclasses`, ...). InfluxDB is written with line protocol over
HA's shared aiohttp session; there is no client library. numpy is not used,
so nothing heavy is imported on the event loop.

The only manifest change is `after_dependencies`
`["frontend", "http", "panel_custom", "websocket_api"]`, for the map panel
(all four are part of HA's default setup; none is a new requirement). The
NeonPlan source needs no manifest entry: it only reads NeonPlan's files. The
map panel is plain ES modules in `frontend/`, with no build step and nothing
downloaded.

## Architecture

Pure modules (no Home Assistant imports, importable by the offline script):

- `trilateration.py`: the solver. A 1/d²-weighted centroid is the default. A
  log-domain Levenberg-Marquardt refinement (Marquardt damping, Huber loss,
  restarts on the circle of the shortest range) is tried with 4 or more
  well-spread anchors and kept only at a true minimum that is no worse than
  the centroid and inside the anchors' bounding box + 2 m. Also the display
  EMA. Statuses: `ok`, `collinear`, `insufficient_anchors`, `not_converged`.
- `scanner_identity.py`: resolves address-keyed per-scanner settings onto the
  current scanners: exact address, then the stored `unique_id`, then any
  stored identity against the scanner's address, `unique_id`, BLE or WiFi MAC.
  Merges edits without dropping offline scanners.
- `calibration.py`: robust fit of the global attenuation and per-scanner RSSI
  offsets (with shrinkage for scanners heard at few spots, and leave-one-out
  cross-validation of the resulting position error).
- `rooms.py`: polygon parsing and validation, and the room classifier: the
  share of the fix's accuracy circle inside each room, with a 0.3 m edge
  tolerance and hysteresis (switch at once on a clear margin, or after 3
  consecutive fixes).
- `geo.py`: local metres to latitude/longitude on a tangent plane (anchor,
  rotation, y-down; positions are always metres, so there is no scale).
- `neonplan.py`: reads the layout fields of a NeonPlan 3D plan (scanner pins,
  room and outdoor-area outlines, floor links), with NeonPlan's own size
  limits. NeonPlan `x`/`z` become Bermuda `x`/`y`.

Home Assistant side:

- `positioning.py`: glue between Bermuda devices and the solver. Builds the
  anchors from `scanner_positions` via `scanner_identity`, collects one range
  per placed scanner (freshest advert within 6 s, the same max_radius filter
  as the area race, a rotation guard for fresh MACs, down-weighting of
  USB/BlueZ scanners), gates to the floor of the device's Area, solves,
  smooths and writes plain values onto the device. Also the Position area
  update, and the one stale rule and "is this fix published" test
  (`fix_is_stale`, `shown_status`, `has_published_fix`) that the coordinator
  and all three position entities use.
- `entity.py`: `BermudaViewEntity`, the rate limit shared by the Position
  sensor, the Position area sensor and the Map position tracker. Each adds
  only its own "publish at once" rule (the Euclidean deadband for the fix; a
  room or floor change for the area sensor). The existing `_cached_ratelimit`
  is not used because it is biased for signed coordinates.
- `area_selection.py`: the area race, moved out of `coordinator.py`, plus the
  floor vote.
- `coordinator.py`: a position step after area selection, only when
  `trilat_enabled`; a 50 ms step-time warning; the new options in the
  defaults and the options whitelist; `record_marker`; history start/stop;
  masking of location options and `position_*` fields in redacted dumps;
  RSSI offsets resolved onto scanner devices when the scanner list changes.
- `sensor.py`: `BermudaSensorPosition` and `BermudaSensorPositionArea`, on
  `entity.BermudaViewEntity`. Also a fix for the per-scanner distance
  sensors' attributes.
- `device_tracker.py`: `BermudaGeoTracker` (the Map position tracker).
- `history.py`, `history_influx.py`, `history_wiring.py`: a backend-agnostic
  recorder that buffers on the event loop and flushes in batches (every 5 s)
  through the executor (SQLite) or async HTTP (InfluxDB), with retention, a
  size cap, marker queueing and a bounded shutdown flush. InfluxDB redirects
  are never followed (a 3xx is a configuration error).
- `backup.py`: HA's backup platform. Before a backup the SQLite history is
  flushed, its WAL checkpointed and its writes paused; they resume after.
  Removing the config entry deletes the history file.
- `calibration_capture.py`: the calibration actions and their persistent
  store (an HA `Store`, removed with the config entry).
- `config_flow.py`: the new options steps; the Calibration 2 save now merges.
- `neonplan_sync.py`: the NeonPlan layout source. Reads NeonPlan's stores in
  the executor (never writes them), matches rooms to HA areas and pins to
  scanners through HA's floor, area, device and entity registries, and merges
  the result into `scanner_positions` and `room_polygons`. It records which
  entries it owns (`neonplan_owned`), so manual entries are left alone and a
  removed pin or room removes only its own entry. The options step previews
  the same merge; a one-minute check and `bermuda.sync_layout` apply it
  without a reload.
- `map_panel.py`, `map_websocket.py`, `frontend/`: the Bermuda map. An
  admin-only custom panel (`panel_custom`, `require_admin`) served from a
  static path, and two admin-only websocket commands: `bermuda/map/layout`
  (placed scanners, room shapes and tracked devices) and
  `bermuda/map/subscribe` (an initial snapshot, then one event per
  coordinator update, for up to 50 chosen devices). A subscription marks its
  devices as used, so they are solved while the page is open, and releases
  them when it closes. Only published fixes are sent.
- `scripts/trilat_eval.py`: offline evaluation of a history file against the
  markers, with `--replay` to re-solve with other settings.

## What is added

**Options menu entries** (Bermuda > Configure):

| Menu entry | Options (defaults) |
|---|---|
| Global Options | `floor_vote` (False) |
| Trilateration: scanner positions | `trilat_enabled` (False), `scanner_positions` ({}), `map_panel` (False: show the Bermuda map in the sidebar) |
| Room shapes (Position area) | `room_polygons` ({}) |
| Position history | `history_backend` ("off"), `history_devices` ([]), `history_retention_days` (7), `history_max_size_mb` (256), `history_influx_url`, `history_influx_org`, `history_influx_bucket`, `history_influx_token`, `history_influx_verify_ssl` (True) |
| Layout source | `layout_source` ("manual"; or "neonplan"), `neonplan_plan` ("main") |
| Map output (latitude/longitude) | `geo_enabled` (False), `geo_latitude` / `geo_longitude` (None: HA's home location), `geo_rotation` (0), `geo_y_down` (True) |

Plus `scanner_identities` ({}), written alongside `rssi_offsets`, and
`neonplan_owned` (the scanner positions and room shapes the NeonPlan source
manages), written by the sync. All keys are in the coordinator's defaults and
its options whitelist.

**Entities** (all disabled by default, all per tracked device):

- `sensor.<device>_position` (translation key `position`), created while
  `trilat_enabled`.
- `sensor.<device>_position_area` (`position_area`), created while
  `trilat_enabled` and at least one room shape is saved.
- `device_tracker.<device>_map_position` (`geo`), created while
  `trilat_enabled` and `geo_enabled`.

Only devices with one of these enabled, or chosen for the position history
while it records, are solved; the entities register themselves with the
coordinator while they are added to HA, so the set is not rebuilt per cycle.

**Actions** (all admin-only; scripts and automations are unaffected):

- `bermuda.record_marker`: a ground-truth marker in the position history.
- `bermuda.calibration_capture`, `bermuda.calibration_status`,
  `bermuda.calibration_solve` (`apply: true` saves), `bermuda.calibration_clear`.
- `bermuda.sync_layout`: read the NeonPlan plan now (an optional response
  lists counts and problems, without coordinates; manual mode changes
  nothing).

**Sidebar panel**: **Bermuda map**, admin-only and read-only, while
`trilat_enabled` and `map_panel` are on. Its websocket commands
(`bermuda/map/layout`, `bermuda/map/subscribe`) are admin-only too.

**Diagnostics** gain `trilateration` (counts only) and `position_history`
(backend kind and counters, no URL, token or positions).

**Docs**: a README "Position (trilateration)" section, `docs/calibration.md`
and `docs/trilateration-walkthrough.md`. Only `translations/en.json` has the
new strings; other languages fall back to English.

## Behaviour changes for existing users

These apply whether or not trilateration is enabled:

- **RSSI offsets follow a scanner whose address changes.** Offsets are still
  saved as `rssi_offsets` `{address: number}` (so a downgrade still reads
  them), with each scanner's `unique_id` in the new `scanner_identities`
  option. When no scanner has the saved address, the offset is matched by
  `unique_id` and the scanner's BLE/WiFi MACs. An ESPHome proxy that switched
  to reporting its BLE MAC in 2025.3 had its offset silently ignored; after
  this change that old offset applies again, which changes its distances.
  Bermuda logs this once at INFO per scanner, naming the stored address and
  suggesting a re-save.
- **Calibration 2 save merges** into the saved offsets instead of rebuilding
  them from the scanners that are online: offline scanners keep their
  offsets, a deleted or renamed row no longer raises `KeyError` (that
  scanner keeps its saved offset), and a non-numeric value is a form error
  instead of an exception.
- **`bermuda.dump_devices`** gains a description and UI selectors for its
  fields (text for `addresses`, booleans for `configured_devices` and
  `redact`), and the `configured_devices` form default in `services.yaml`
  changes from `true` to `false`. The code always defaulted to `false`, so a
  call that leaves the field out behaves as before; only the pre-filled value
  in **Developer tools > Actions** changes to match it.
- **Per-scanner distance sensors** (filtered and raw) now return their
  `area_id`, `area_name`, `area_scanner_mac` and `area_scanner_name` attributes. The old `hasattr(advert, "source")` check was
  always false.
- **New keys in existing outputs**, empty or `None` while the features are
  off: the diagnostics download gains `trilateration` and
  `position_history`, `bermuda.dump_devices` gains each device's
  `position_*` and floor vote fields (plus each scanner's resolved
  `rssi_offset`), and the options menu and Global Options gain the new (off)
  entries.
- **`bermuda.calibration_solve` no longer accepts `same_floor_only`**
  (earlier builds of this branch only; the action is new in this PR). Only
  pairs on the same floor are ever used, so the field was removed; a script
  or automation that still passes it now fails validation.
- CI: test requirements are re-resolved against HA's
  `package_constraints.txt` (upstream CI failed because a newer habluetooth
  dropped a function the pytest fixtures patch), and the workflow can be run
  by hand.

## Migration and compatibility

- No config entry migration. New keys are read with defaults, and older
  Bermuda versions ignore them.
- `scanner_positions` is `{address: {"x", "y", "unique_id"}}`, resolved with
  the same fallback as the offsets, so positions also survive an address
  change. Offline scanners keep their saved positions and offsets on every
  save.
- The calibration captures are stored in HA's `.storage` per config entry
  and deleted when the entry is removed.
- The SQLite history lives at `<config>/bermuda/position_history.sqlite`
  (schema version 1); it is only created when the SQLite backend is chosen.
- NeonPlan is never written to. Switching `layout_source` back to "manual"
  stops syncing and keeps the current layout as manual entries; if the plan
  is missing or unreadable, the last saved layout stays in use.

## Testing

- The suite grows from 78 tests upstream to over a thousand, and the full
  suite passes with the CI flags (`--timeout=9 -n auto`). New tests are
  deterministic (seeded where random) and each finishes well under the
  timeout.
- Characterization tests for the area race were written and passing before
  `area_selection.py` was extracted, and pass unchanged after it, so the
  extraction and the floor vote (off) are shown not to change which scanner
  wins, the diagnostic text or the side effects.
- The floor vote is tested on the motivating case (a device in a room whose
  floor below has a scanner straight underneath it), on stairs flapping, on
  floors of different sizes (including three that beat each other in a
  circle, and seeded random homes with constant readings, which must change
  floor at most once), and through a real `BermudaDevice`.
- Solver tests cover collinear layouts, too few anchors, saddles, LM falling
  back to the centroid, and bad parameters never raising.
- The options flow is walked through HA's flow manager.
  `tests/test_translations.py` checks `en.json` against the code both ways
  (everything used has text, and no text is left for something that does not
  exist) for: the options and config flow steps and form fields, as shown by
  HA's flow manager (and that each step's placeholders are filled); flow error
  codes and abort reasons read from the source (`errors[...] = ...`,
  `errors = {...}` (plain, annotated or `|=`), `errors.update(...)`,
  `errors={...}`, `async_abort(reason=...)`, and the reasons HA's helpers
  abort with on their own, such as `already_configured` and
  `already_in_progress`, per flow);
  `translation_key=` arguments (exceptions, repair issues, selectors); entity
  translation keys, whether a class attribute or set in a method such as
  `__init__`; and the services, against `services.yaml`. Strings already
  unused upstream (the config flow's username/password/auth, three options
  errors, two entity names) and Calibration 1's literal error sentence are
  allow-listed.
- The new options have tests that they reach `coordinator.options` (the
  whitelist silently drops unknown keys).
- History: SQLite batching, retention, the size cap, shutdown, bad data, the
  InfluxDB check and chunked writes (against a fake server: a refused chunk
  is never resent, chunks written before a transient failure count as
  written, 408/429/5xx are retried), marker queueing and marker writes still
  in flight at shutdown, scanner layout snapshots, and the evaluation script
  on generated files.
- `tests/test_services_yaml.py` compares `services.yaml` with the registered
  service schemas and `en.json`; `tests/test_position_consistency.py` pins
  one stale rule and one rate limit across the position entities.
- NeonPlan: the reader on made-up plans (per-floor size limits, floor links,
  outdoor areas, malformed, corrupt and oversize stores), the merge and
  ownership rules (manual entries kept, relinked and removed rooms, scanners
  that change address), the options preview, the periodic check and
  `sync_layout`.
- Bermuda map: the panel's registration and removal with the options and on
  unload, the admin-only websocket commands (the layout, subscriptions and
  their address checks, losing admin access, releasing devices on close),
  and the frontend's geometry and SVG modules with
  `node --test tests/frontend/*.test.mjs` (run by `tests/test_frontend_js.py`).
- Not yet done: the field walkthrough below on a real install.

## Known limitations

- Accuracy is a few metres, and a static bias remains for a device that is
  not moving. Pitch it as a rough dot on a floorplan.
- Floors with fewer than 3 placed scanners get no position
  (`insufficient_anchors`). A line of scanners gives `collinear`, with an
  inflated accuracy.
- There is no z. Each floor is solved on its own, gated by the floor of the
  device's Area, so a wrong Area near the stairs gives a wrong-floor position
  (the floor vote is meant to reduce that).
- The position never drives the Area or Floor sensors. Only the floor vote,
  when enabled, changes them.
- Calibration cannot separate a device's reference power from a common shift
  of every scanner's offset. It fits the offsets, keeps the device's ref
  power, and warns when all offsets moved by about the same amount.
- Saving any option reloads the entry, which resets smoothing and the
  solver's warm start.
- Only one RSSI per device and scanner reaches Bermuda per cycle, so the
  ranges are noisy; USB/BlueZ scanners get a synthetic timestamp and are
  down-weighted.

**Tuning constants that need field data** (in `const.py`, `trilateration.py`,
`area_selection.py` and `rooms.py`; module constants, not options). The
solver's own knobs are the fields of `trilateration.SolverParams`, whose
`DEFAULT_PARAMS` the live pipeline, the calibration's position check and
`trilat_eval.py --replay` all solve with (through `trilateration.solve_ranges`),
so a value tuned offline is exactly what runs live:

| Constant | Value | Question for field data |
|---|---|---|
| `TRILAT_MAX_AD_AGE` (const.py) | 6 s | Freshness window. Must stay above the ~3 s synthetic age of USB/BlueZ stamps. |
| `SolverParams.min_anchors` / `.lsq_min_anchors` | 3 / 4 | When to publish, and when to try LM. |
| `SolverParams.sigma0` | 6 dB | Base RSSI noise in the LM weights (`--sigma0` in the replay). |
| `SolverParams.warm_start_max_age` | 30 s | An older previous fix is not used as the LM start point, live and in the replay. |
| `SolverParams.ema_alpha` / `TRILAT_DEADBAND_M` (const.py) | 0.35 / 0.5 m | Display smoothing and publish threshold. |
| `TRILAT_STALE_AFTER` (const.py) | 30 s | When a fix reads as `stale`. |
| Centroid vs LM (`SolverParams.use_lsq`) | LM with 4+ well-spread anchors, kept only if it beats the centroid | Keep LM only if `--replay` shows it wins on field data. |
| Range input | `rssi_distance` | vs the geometric mean of `hist_distance` (`--range hist`); both are recorded. |
| `FLOOR_VOTE_TOP_K`, `_WEIGHTS`, `_MISSING_FACTOR`, `_MARGIN`, `_CYCLES` | 3, (3, 2, 1), 3×, 10 %, 3 | Floor vote scoring and hysteresis. |
| `EDGE_TOLERANCE`, `SWITCH_MARGIN`, `SWITCH_FIXES` | 0.3 m, 0.15, 3 | Room classifier tolerance and hysteresis. |
| `TRILAT_STEP_WARN` | 50 ms | Step-time warning on slower hosts. |

## Field walkthrough checklist

Before promoting anything out of "experimental", on at least one real install:

- [ ] Place all scanners; check the options preview shows at least 3 placed
      scanners on each floor to be tested.
- [ ] Calibrate: capture about 5-10 spots per floor, run
      `calibration_solve`, compare `current` with `proposed_cross_validated`,
      and apply.
- [ ] Turn on Position history (SQLite) for one or two test devices only.
- [ ] Walk about 10 marked spots per floor with `record_marker` and a
      `duration_s`: next to scanners, mid-room, rooms without a scanner, near
      stairs and outside walls.
- [ ] Run `scripts/trilat_eval.py --device ...` and `--replay`, and record the
      overall median, p90, "in radius", "room ok" and "floor ok".
- [ ] Compare `floor_vote` off against on for "floor ok", especially at spots
      above a scanner on the floor below.
- [ ] Compare `replay-centroid` with `replay-lsq`, and `--range hist` with the
      default, to decide the defaults above.
- [ ] With room shapes drawn, compare "pos room ok" with "room ok" for rooms
      with and without a scanner.
- [ ] Enable a Map position tracker and check rotation and y direction by
      walking along the x axis.
- [ ] Check the log for the 50 ms position-step warning and for INFO lines
      about RSSI offsets matched by fallback.
- [ ] Confirm the diagnostics download and `dump_devices` with `redact: true`
      contain no coordinates, scanner positions, room shapes, map anchor, or
      InfluxDB URL, organisation or bucket.
- [ ] With SQLite history on, make an HA backup and check the log shows no
      history errors and recording carries on afterwards.
- [ ] If NeonPlan 3D is installed: switch the layout source to NeonPlan,
      check the preview's room and scanner counts, then move a pin and check
      the position follows within a minute (or after `sync_layout`).
- [ ] Open the Bermuda map as an admin and check the dots match the Position
      sensors, and that a non-admin user does not get the panel.

## Suggested PR split

1. CI constraints fix; per-scanner distance sensor attributes fix.
2. Characterization tests for the area race, then the `area_selection.py`
   extraction (no behaviour change).
3. `scanner_identity.py`, RSSI offsets following their scanner, and the
   Calibration 2 merge-on-save fix.
4. Solver, positioning, the trilateration options step and the Position
   sensor.
5. Floor vote.
6. Position history (SQLite), `record_marker`, `scripts/trilat_eval.py` and
   the walkthrough; then the InfluxDB backend.
7. Calibration helper.
8. Room shapes and the Position area sensor.
9. Map position tracker.
10. NeonPlan 3D layout source and `bermuda.sync_layout` (needs 4 and 8: it
    fills `scanner_positions` and `room_polygons`).
11. The Bermuda map panel and its websocket commands, with the
    `after_dependencies` manifest change (needs 4; shows room shapes when 8
    is in).

🤖 Generated with [Claude Code](https://claude.com/claude-code)
