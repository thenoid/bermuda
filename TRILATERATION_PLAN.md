# Bermuda Trilateration: Implementation Plan (Lead Architect, final)

## 0. Decisions (2027-01-01). These override anything below that conflicts with them.

1. **Upstream strategy:** build the whole feature (Phases 0–4) in a fork first, then open the upstream issue and PRs with real field data. Keep the work splittable into small PRs.
2. **Entity shape:** one Position sensor per device, as in §3.7. State is the accuracy in m; attributes are x, y, floor_id, anchors, method and status.
3. **Multi-level homes:** no z. Each floor gets its own x/y using only scanners on that floor (§3.6).
4. **New, early step, the floor vote:** choose the floor by how well each floor's *group* of scanners hears the device, instead of the single nearest scanner. The motivating case: a device in a ground-floor living room gets assigned to a basement room directly below it. This changes area/floor selection, which reverses §3.8 and §7 debate 10 for floor choice only. So extract `area_selection.py` first, with no behaviour change, and put the floor vote behind an option, tested against the field data. It benefits both the existing Area/Floor sensors and position gating.
5. **History:**
   - The HA recorder never stores x/y; `x`, `y` and `anchors` are always unrecorded.
   - New option "Position history: Off / SQLite file / InfluxDB", default Off.
   - **SQLite comes first:** stdlib `sqlite3`, a file in the HA config directory, batched writes in the executor, with retention/rotation. The P0.4 eval script reads this file, replacing the "dump_devices every 5 s" capture.
   - **InfluxDB comes second:** line protocol over HTTP using HA's shared aiohttp session, with URL, token and bucket in options.
   - Neither adds a manifest requirement. Rows include the raw per-scanner ranges as well as the fix.
6. **Scanner identity:** scanner positions are stored by address with a `unique_id` fallback (§3.2). `CONF_RSSI_OFFSETS` gets the same fallback in its own small PR.
7. **Phase 4 extras:** all three are in scope, built in this order:
   1. the calibration helper;
   2. room polygons, for rooms with no scanner (hallways, bathrooms, closets, small offices, a porch and the like);
   3. lat/long map output, as a separate opt-in TrackerEntity so the existing BaseScannerEntity tracker is untouched (see the #761 caveat).
8. **Field data:** the developer will run the full marked-spot ground-truth procedure in their home.
9. **Reference install:**
   - HA Container on x86_64, a current HA release and Python 3.14.
   - Some hundreds of active devices.
   - A three-level house with about three scanners per room, plus a small room with two scanners and outdoor scanners. Only that small room falls below the 3-anchor minimum.
   - Performance budget is not a concern on this hardware, but keep the 50 ms step warning for slower hosts.

### 0.1 Implementation notes (deviations made during the build)

Where the code differs from the sections below, the code is right. The notable differences:

- **One owner for the solver's parameters**: the tunables of a solve (`min_anchors` 3, `use_lsq`, `lsq_min_anchors` 4, `sigma0` 6 dB, `warm_start_max_age` 30 s, `ema_alpha` 0.35, `ema_reset_after` 30 s) are the fields of `trilateration.SolverParams`, and `trilateration.solve_ranges` is the one entry point that applies them (including the LM-anchor gate and the warm-start age rule). The live pipeline (`positioning.solve_device`), the calibration's position check and `scripts/trilat_eval.py --replay` all call it with `DEFAULT_PARAMS`. The `TRILAT_MIN_ANCHORS`, `TRILAT_SIGMA0_DB` and `TRILAT_EMA_ALPHA` constants named below (§3.3, §4) no longer exist in const.py. The live path also drops a warm start older than 30 s, as the replay always did: a fix that old no longer says where the device is (it is the stale time and the EMA reset time too), and the rule has to be the same in both for the replay to measure the live solver.
- **No map scale**: the map output has no `geo_scale` option. Positions are always metres (the solver compares them with ranges in metres), so any scale but 1 was wrong. A saved `geo_scale` is ignored and dropped on the next options save.
- **LM refinement** (§3.4): the log-domain LM uses Marquardt damping (`λ·diag(J'WJ)`, λ₀ = 0.01) and a Huber loss (c = 1.345 σ), not a plain weighted fit. It starts from the centroid (or the previous fix) and, only if that run stops short of a true minimum, is retried from 8 starts on the circle of the shortest range. A result is kept only at a true minimum (not a saddle), no worse than the centroid and inside the anchor bounding box + 2 m. The iteration cap is 20, not 10.
- **SQLite retention** (§0.5): rows older than **7 days** are deleted hourly, and a **256 MB** size cap deletes the oldest samples (down to 90 %). Both are options (the cap takes 10 to 10,240 MB). The file is in every HA backup (the backend flushes, checkpoints and pauses during one), and removing the integration deletes it. Markers and the scanner layout are never deleted.
- **`device.position_ranges`** holds 4-tuples `(scanner address, distance m, age s, weight multiplier)`, in the order of `history.RangeObs`; history rows add the advert's raw RSSI and the geometric mean of its `hist_distance`.
- **`bermuda.record_marker` fields** are `label`, `x`, `y`, `floor`, `area`, `device`, `note` and `duration_s`. `floor`, `area` and `device` take an id or a name; `duration_s` sets `ts_end`, and without it a marker lasts until the next one. It is admin-only (like `dump_devices` and the calibration services). It answers within a few seconds: a marker the backend does not take in time is queued and written with the next flush (`status: queued`).
- **InfluxDB**: the options-flow check writes one `bermuda_check` point and needs a 2xx; the organisation is required. Writes go in chunks of whole samples, so a refused chunk loses only its own samples. Once HA is stopping, all writes together get at most 5 s.
- **Calibration does not fit ref_power.** It fits the global attenuation `n` and per-scanner RSSI offsets only. A per-device ref_power is indistinguishable from a common offset shift, so each spot uses the ref_power Bermuda uses for its device now. It uses only (spot, scanner) pairs on the same floor, always (there is no `same_floor_only` option): with no z, the distance across floors is unknown.
- **Floor vote**: each floor is scored from the rank-weighted mean (weights 3, 2, 1) of its nearest `k = min(3, known)` heard scanners. A known but unheard scanner counts as 3× the floor's nearest distance. Two floors are compared on the same number of ranks (as many as the floor with fewer has), so small floors are not favoured; each floor is compared with a reference floor (the current one, else the nearest scanner's floor), which another floor must beat by 10 % (for 3 consecutive cycles when it is the current floor) while no floor beats that floor in turn. Pairwise "beats" on different rank counts is not transitive (three floors can beat each other in a circle), so only moving to a floor nothing beats is what keeps constant readings from flapping: the floor then changes at most once. `known` comes from a per-cycle roster of scanners (with an area) heard in the last 60 s, and is never less than the floor's scanners with an advert for the device.
- **Position sensor attributes** (§0.2): besides x, y, floor_id, anchors, method and status there is `floor_name`. The state (accuracy) is rounded to 0.5 m and x/y to 0.1 m; x/y are published only for status `ok` and `collinear`.
- **User-facing documentation** is the README's "Position (trilateration)" section, docs/calibration.md and docs/trilateration-walkthrough.md. Where they and this plan differ on behaviour, they (and the code) are right; docs/PR_DESCRIPTION.md is the draft upstream PR text.
- **The stale rule is applied in two places, from one helper** (`positioning.fix_is_stale`): the coordinator sets status `stale` after `TRILAT_STALE_AFTER` (30 s) without a fresh solve, and the Position sensor, Position area sensor and map tracker apply the same test when they render (`positioning.has_published_fix`). So a fix also reads as stale in a cycle where the coordinator did not run the position step. The three entities share one rate limit (`entity.BermudaViewEntity`).
- **Only used positions are solved**: a tracked device is solved only while it has an enabled Position, Position area or map tracker entity (they register with the coordinator from `BermudaViewEntity.async_added_to_hass`), or is a position history device while the recorder runs. LM is not capped to the nearest anchors: on synthetic homes with 20-36 anchors a cap of 8 doubled the p90 error for about 0.1 ms per solve.

Repo: bermuda (main @ cc780ea). This is a read-only analysis: no files were changed.
In the citations below, "verified" means I re-read the code in this session, and "critic-verified" means a critic verified it and I did not re-check. Anything marked as an assumption is one.

---

## 1. Summary

**What we will build.** An opt-in, experimental, informational "estimated position" for each tracked device:
- Inputs are scanner coordinates entered by the user, in metres, in one global frame.
- It is computed in pure Python after area selection.
- It uses only scanners on the same floor as the device's current area winner.
- It is published as one disabled-by-default sensor per device: state is the accuracy in m, attributes are x, y, floor_id, anchors, method and status.
- It is meant to drive floorplan cards such as ha-floorplan or picture-elements.
- The default estimator is a 1/d²-weighted centroid. A log-domain Levenberg-Marquardt (LM) refinement is built but only runs when ≥4 well-spread anchors are heard, and it becomes the default only if field data shows it wins.

**What we will NOT build (in this plan's MVP scope).**
- Position-driven Area/Floor selection.
- MDS or any auto-layout from scanner-to-scanner RSSI.
- A lat/long TrackerEntity.
- Room polygons.
- numpy, scipy or scikit-learn (manifest `requirements` stays `[]`).
- Kalman, particle-filter or negative-information solvers.
- Services for layout editing.
- Translations beyond en.json.
- Merging origin/agittins-trilat. It will be superseded.

**Honest expected accuracy** (from critic simulations; field data must confirm):
- About 2–2.5 m median and about 5 m p90 in a typical home with 4 scanners on one floor, after calibration.
- Even for a stationary device, a static bias floor of about 1.8 m remains after averaging 30 cycles.
- Room correctness from position is roughly the same as the current nearest-scanner race in rooms that have a scanner (81.7% vs 81.3%).
- The only real gain is rooms with no scanner, and even there recall is only about 43%.
- Homes with fewer than 3 positioned scanners on a floor (for example one proxy per floor) get nothing; the feature reports `insufficient_anchors`.
- Pitch it as "a rough dot on a floorplan", not "better room tracking".

---

## 2. Key facts established, and debunked assumptions

### 2.1 Verified code facts (file:line)

| Fact | Where |
|---|---|
| The update loop runs in this order: gather adverts, `update_metadevices` (675), `calculate_data` for **all** devices (681-683), area selection (685), then entity creation and pruning. It is synchronous in the event loop (`_async_update_data` calls `_internal` directly). | coordinator.py:640-643, 665-685 |
| A re-entrancy guard skips a cycle if the previous one overruns. | coordinator.py:663-667 |
| Cadence is 1.05 s. | const.py:55 |
| Area selection runs only for `create_sensor` devices. | coordinator.py:1285-1293 |
| The area race is `_refresh_area_by_min_distance`. It rejects adverts older than `AREA_MAX_AD_AGE`, adverts with `rssi_distance > per-scanner max_radius or global`, and adverts with no area, then applies the winner via `apply_scanner_selection`. | coordinator.py:1358-1530, 1398-1411, 1530 |
| `apply_scanner_selection` sets `area_advert` and the area/floor from the winning advert. This means the floor of the area winner exists only **after** line 685. | bermuda_device.py:667-697 |
| `AREA_MAX_AD_AGE = max(30/3, 2*1.05) = 10 s`, `DISTANCE_TIMEOUT = 30`, `HIST_KEEP_COUNT = 10`, smoothing samples 20, max velocity 3 m/s, attenuation 3. | const.py:68, 72, 150, 192, 168, 177 |
| USB/BlueZ scanners get a synthetic stamp of `now - 3.0`, and only when RSSI changes. Otherwise there is no update. | bermuda_advert.py:184-190 |
| `hist_rssi` stores **raw** RSSI with no offset applied. The offset and ref_power are applied only when distance is computed. `hist_distance` is appended only on genuinely new readings. | bermuda_advert.py:205-207, 299-310 |
| "DEVICE HAS ARRIVED": the first reading on a fresh advert is accepted raw, with no smoothing. | bermuda_advert.py:394-404 |
| `hist_distance_by_interval` receives an entry every cycle, duplicating the last raw value when there is no new advert. Smoothing averages a running minimum and uses it only if it is lower than raw, so it is short-biased by design. | bermuda_advert.py:415-509 |
| Metadevices copy each `(source_mac, scanner)` advert by reference, so several adverts can exist for one scanner. `get_scanner` does an O(n) scan for the freshest. | coordinator.py:1204-1205; bermuda_device.py:699-715 |
| Scanner `unique_id` is the wifi/devreg MAC, kept through the ESPHome 2025.3 switch to reporting the BLE MAC. `address_ble_mac` and `address_wifi_mac` also exist. | bermuda_device.py:408-415 |
| `floor_level` comes from the HA floor registry. HA areas have no geometry. | bermuda_device.py:444-506 (470) |
| Options whitelist: defaults are set at 250-259, and only 8 keys are copied at 266-276. `CONF_UPDATE_INTERVAL` is not whitelisted and is read directly at entity.py:52, so two access patterns already exist. | coordinator.py:250-276; entity.py:52 |
| `_cached_ratelimit` defaults to `fast_falling=True`. Passing `interval=` permanently overwrites `bermuda_update_interval`. Every entity writes state every cycle. | entity.py:57-85, 101 |
| `BermudaSensor.entity_registry_enabled_default` is name-based (Area/Distance/Floor only). | sensor.py:211-213 |
| The Floor sensor is gated by `have_floors`, which is computed once at init. | sensor.py:74-75 (critic-verified: coordinator.py:207, 316-324) |
| `to_dict` serialises `vars(self)`. The check `val in [self._coordinator, ...]` uses `==`, so an ndarray attribute would raise ValueError. Unknown types fall through to `out[var]=val`. | bermuda_device.py:870-899 (879, 898) |
| **New, my own check:** `redact_data` only washes MAC-like strings. Floats and coordinates pass through untouched, so diagnostics do **not** redact positions automatically. | coordinator.py:1762-1796; diagnostics.py:26-34 |
| `calibration2_scanners` save rebuilds the dict from `coordinator.scanner_list` only. It indexes `user_input[...][scanner_name]`, so a deleted or renamed row raises KeyError. It replaces `CONF_RSSI_OFFSETS` wholesale, so offline scanners lose their offsets. | config_flow.py:474-486 |
| The options menu is at config_flow.py:187-196. Saving options triggers a full entry reload, which resets all smoothing state. | config_flow.py:187-196; __init__.py:137, 234 |
| The device tracker is deliberately a `BaseScannerEntity` (no lat/long), after a zone/person fix. | device_tracker.py:63-73 (critic: commit d2b8f37, #761) |
| Pre-existing bug: `hasattr(devscanner, "source")`. BermudaAdvert has no `source`, so per-scanner distance sensors always return no attributes. | sensor.py:405 |
| manifest `requirements: []`. CI runs pytest with `--timeout=9` and `-n auto`. | manifest.json:17; .github/workflows/tests.yaml:104-105 |
| The prototype is a standalone script. It imports sklearn and scipy at the top (sklearn is not in the manifest), runs demo code and prints at import time, and was last touched 2024-07-11. | `git show origin/agittins-trilat:custom_components/bermuda/trilateration.py`; e598d2a |

**Critic-verified, not re-checked by me:**
- Only one RSSI per (device, scanner) per cycle reaches Bermuda, because `discovered_devices_and_advertisement_data` holds only the latest (coordinator.py:769-779).
- Scanners are never added to `coordinator.metadevices` (1053-1054, 1101-1102), so no scanner-to-scanner matrix exists.
- HA core pins numpy==2.3.2 and ships no scipy or sklearn.
- HA's loader defaults `import_executor` to True.

### 2.2 Debunked or corrected assumptions

1. **"Trilateration will beat the current area logic."** Refuted. Simulated room correctness is at parity in rooms with a scanner, and the real race also has hysteresis. Correction: position is informational and never drives Area/Floor.
2. **"A robust MAP solver (asymmetric Huber, negative info, Kalman prior, chi² gate, multi-start) is needed."** Weakened. The robust loss moved the median by less than 0.1 m. A 1/d² weighted centroid matched or beat LM on p90 in every realistic layout (3.85 vs 5.31 m for one scanner per room; 5.01 vs 8.27 m for a linear flat). Correction: centroid by default, LM gated.
3. **"Kalman or alpha-beta filtering will give an accurate dot."** Weakened. Filtering removes jitter but not the static bias floor of about 1.8 m. Correction: a display-only EMA, plus an honest accuracy value.
4. **"Never feed rssi_distance; use a raw dB window."** Weakened. The bias is real (0.63–0.81× of true, depending on advert rate), but its cost in position is small, and smoothed input was *better* on walking median (2.19 vs 2.60 m). Only about one sample per scanner per cycle exists, so a 3–5 s window holds only 1–5 samples. Correction: see §7, debate 2.
5. **"MDS auto-layout, even as a suggestion."** Refuted. Placement error was 2.2–3.9 m median even with truth-aligned Procrustes, and the needed data does not exist today. Correction: dropped.
6. **"z = floor_level × floor_height gives 2.5D for free."** Weakened. Cross-floor ranges are dominated by floor attenuation: naive 3.39 m, with known dz 2.97 m, same-floor-only 2.53 m median. Correction: same-floor gating only, no z.
7. **"Insert between calculate_data and area selection (683/685)."** Refuted. Floor gating needs the area winner. Correction: insert after coordinator.py:685.
8. **"Reuse `_cached_ratelimit` with state_class MEASUREMENT for X/Y."** Refuted. `fast_falling` (entity.py:57, 75) biases signed coordinates, and long-term statistics of a coordinate are meaningless. Correction: a new Euclidean-deadband limiter and no state_class.
9. **"Lazily import numpy if needed."** Refuted. A lazy import from the update path would run the first numpy import on the event loop, whereas module-top imports already run in the import executor (critic, from HA loader). Correction: no numpy at all.
10. **"A pure-Python solve costs microseconds."** Weakened. It is about 0.1–0.15 ms per cold LM solve on a Mac, and an assumed 5–10× slower on a Pi. The centroid is effectively free. Correction: time the step and warn on overrun.
11. **"The solver is testable without HA."** Weakened. `custom_components/bermuda/__init__.py` imports HA at package import, and the autouse fixtures in tests/conftest.py apply to every test. Correction: the module has no HA imports, but its tests still run inside the pytest-HA environment and must stay under 9 s each.
12. **"Copy calibration2's options step."** Weakened. Its save logic drops offline scanners and raises KeyError on edited rows (config_flow.py:474-486). Correction: copy the UI only, and merge with validation.
13. **"Extract area_selection.py as a P0 prerequisite."** Weakened. The MVP doesn't need it, and the race is the most actively fixed code in the repo (#690, #798). Correction: defer it until position ever drives area.
14. **"Use a freshness cap of about 3 s."** (Critic 1's suggestion.) My correction: this would **permanently exclude USB/BlueZ scanners**, because their synthetic stamp already starts at `now - 3.0` (bermuda_advert.py:187). The cap must be at least 5 s, with age-based down-weighting.
15. **"De-duplication per scanner is sufficient for metadevices."** Incomplete. A freshly rotated MAC's advert starts raw and unsmoothed (bermuda_advert.py:394-404), which steps the position by about 4–5 dB of relative bias. Correction: prefer a smoothed advert during the overlap.
16. **"Diagnostics redaction covers positions."** False (my own check, coordinator.py:1762-1796). Correction: strip position fields explicitly when `redact=True`.

---

## 3. Design

### 3.1 Data flow

```
_async_update_data_internal (coordinator.py:645+)
  gather adverts -> update_metadevices -> calculate_data (all devices, 681-683)
  -> _refresh_areas_by_min_distance()            # 685, unchanged
  -> self._refresh_positions(nowstamp)           # NEW, only if CONF_TRILAT_ENABLED and >=1 positioned scanner
  -> entity creation / prune (unchanged)
```

`_refresh_positions` does the following:
1. It runs whenever the feature is enabled, even with no anchors. Without anchors nothing is solved, but existing fixes still age: each becomes `stale` once it is older than `TRILAT_STALE_AFTER` (30 s), so positions go stale when every placed scanner disappears. A device that stops being tracked has its fix cleared.
2. For each device with `device.create_sensor`:
   1. Skip the solve if there are no anchors or no advert has a stamp newer than the last solve. The previous fix then ages, and its status becomes `stale` after 30 s.
   2. `ranges = positioning.collect_ranges(device, anchors, nowstamp, options)`.
   3. `fix = trilateration.solve(ranges_as_anchor_tuples, prev=self._trilat_state.get(addr))`.
   4. `positioning.apply_fix(device, fix, state)` writes plain floats, ints and strings onto the device.
3. Time the whole step with `monotonic_time_coarse`, and warn via `_LOGGER_SPAM_LESS` if it takes more than 50 ms.

### 3.2 Module layout

- **`custom_components/bermuda/trilateration.py`**: pure math with no HA or numpy imports. It replaces the prototype by name only.
  - `@dataclass(frozen=True, slots=True) class Obs: x: float; y: float; d: float; age: float; weight_mult: float = 1.0`
  - `@dataclass(frozen=True, slots=True) class Fix: x: float|None; y: float|None; accuracy: float|None; n: int; method: str; status: str; iterations: int = 0`
  - `status` is one of `ok`, `insufficient_anchors`, `collinear`, `not_converged`.
  - `method` is one of `centroid`, `lsq`, `none`.
  - Functions: `weighted_centroid(obs, v_max)`, `lm_refine(obs, x0, n_att, sigma0, v_max, max_iter=10)`, `anchor_spread(obs) -> (λmin, λmax)`, `solve(obs, *, n_att, v_max, min_anchors=3, use_lsq=False) -> Fix`.
- **`custom_components/bermuda/positioning.py`**: the HA-aware adapter. It imports only Bermuda types and consts.
  - `build_anchors(coordinator) -> dict[scanner_address, (x, y, floor_id)]`. It resolves `CONF_SCANNER_POSITIONS` entries by `address`, falling back to matching the stored `unique_id` against `scanner.unique_id`, `address_ble_mac` or `address_wifi_mac` (bermuda_device.py:413-415). It is rebuilt on `SIGNAL_SCANNERS_CHANGED` and at init.
  - `collect_ranges(device, anchors, nowstamp, options) -> list[Obs]`.
  - `apply_fix(device, fix, filter_state)`.
- **`bermuda_device.py`**: new method `freshest_adverts_by_scanner(max_age, nowstamp, min_history=3) -> dict[str, BermudaAdvert]`, built in one pass. New plain attributes: `position_x`, `position_y`, `position_accuracy`, `position_anchors` (int), `position_method`, `position_status`, `position_floor_id`, `position_stamp`.
- **`coordinator.py`**:
  - `_refresh_positions`.
  - Per-device filter state in `self._trilat_state: dict[str, tuple]`. It is kept off BermudaDevice so it never reaches `to_dict`.
  - `self._trilat_anchors`.
  - The new options in both the defaults and the whitelist.
- **`const.py`**:
  - `CONF_TRILAT_ENABLED` (default False).
  - `CONF_SCANNER_POSITIONS` (default `{}`).
  - `TRILAT_MAX_AD_AGE = 6.0`.
  - `TRILAT_MIN_ANCHORS = 3`.
  - `TRILAT_SIGMA0_DB = 6.0`.
  - `TRILAT_EMA_ALPHA = 0.35`.
  - `TRILAT_DEADBAND_M = 0.5`.
  - These are module constants, not user options, to keep the support surface small.

### 3.3 Range collection (`collect_ranges`)

1. Take one advert per scanner: the freshest, where `stamp ≥ now − TRILAT_MAX_AD_AGE`, `rssi_distance is not None`, and `rssi_distance ≤ (scanner.max_radius or CONF_MAX_RADIUS)`. These filters mirror coordinator.py:1398-1411.
2. **Rotation guard:** if the freshest advert has fewer than 3 entries in `hist_distance_by_interval` and another advert for the same scanner passes the filters, use the other one. If no alternative exists, set `weight_mult = 0.5`.
3. **Floor gate:** keep only anchors whose floor_id equals the floor of `device.area_advert.scanner_device`. If the device has no area winner, emit no observations, and the status becomes `insufficient_anchors`. If the home has no floors at all (floor_id None everywhere), all anchors are used.
4. **USB/BlueZ scanners** (`not scanner.is_remote_scanner`, bermuda_device.py:238-244) get `weight_mult *= 0.5`.
5. **Range value:** MVP uses `advert.rssi_distance`. The alternative, the geometric mean of `hist_distance` entries within the window, is implemented only in the offline eval harness (Phase 0) and promoted only if it wins. See §7, debate 2.

### 3.4 Algorithm and math

Let s_i be the anchor xy, d_i the range, a_i the age in seconds, v = CONF_MAX_VELOCITY, n = CONF_ATTENUATION, and m_i = weight_mult.

**Gating.**
- If fewer than 3 observations are left, return status `insufficient_anchors` with x and y set to None.
- Compute the weighted scatter of the anchors. If sqrt(λmin) < 1.0 m (collinear), still compute the centroid but set status `collinear` and set accuracy to max(accuracy, sqrt(λmax)/2).

**Default estimator: weighted centroid.**
- w_i = m_i / (max(d_i, 0.5)² · (1 + (v·a_i/max(d_i, 0.5))²))
- x̂ = Σ w_i s_i / Σ w_i
- Because it is a convex combination, it cannot mirror-flip or diverge. It is also biased toward the interior of the hull (accepted; documented).

**Heuristic accuracy for the centroid.**
- acc = max(1.5, sqrt(Σ w_i (‖x̂ − s_i‖ − d_i)² / Σ w_i))
- This is labelled "heuristic" in the docs, and it is what the Phase 0 harness calibrates against truth.

**Optional refinement: log-domain weighted LM.** Used only when `use_lsq` is on, at least 4 observations exist, and the status is not collinear.
- k = 10n / ln 10
- Residual: r_i(x) = k · ln(‖x − s_i‖ / d_i), in dB
- σ_i² = σ0² + (k·v·a_i/d_i)², with σ0 = 6 dB; W_i = m_i/σ_i²
- Jacobian: J_i = k (x − s_i)ᵀ / max(‖x − s_i‖, 0.3)²
- Step: (JᵀWJ + λ·diag(JᵀWJ)) δ = −JᵀW r. This is a closed-form 2×2 solve. Start at x0 = x̂, with λ₀ = 1e-2, ×10 on cost increase and ÷10 on decrease. Stop at most at 10 iterations, or when ‖δ‖ < 0.05 m.
- Accept the LM result only if it converged, the cost dropped, and the point lies inside the anchor bounding box expanded by 2 m. Otherwise fall back to the centroid with method `centroid`.
- Accuracy is sqrt(λmax((JᵀWJ)⁻¹)) in metres; the units work out because J is in dB/m and W in 1/dB².
- The prototype's residual ‖x − c‖ − r is kept in spirit, but moved to the log domain. Its distance-weighted initial guess (prototype lines 48-53) is replaced.

**Display smoothing.** Use an EMA on the published x/y: x_t = α·x̂ + (1 − α)·x_{t−1}, with α = 0.35. It resets when the previous fix is more than 30 s old or the floor changes. The state is held in `coordinator._trilat_state`. This smooths only the display; accuracy is reported unsmoothed.

**Performance.** The centroid is O(N) per device. LM costs about 0.1–0.15 ms per solve on a Mac and an assumed ≤1 ms on a Pi, with ≤50 tracked devices and ≤15 scanners. Solving only on fresh stamps keeps the step well under 50 ms. No executor is needed: adverts are mutated in-loop, so an executor would need snapshots.

### 3.5 Scanner-position sourcing

- **Options-flow step `trilat_positions`**, menu label "Trilateration: scanner positions", added to config_flow.py:187-196.
  - **UI:** an ObjectSelector keyed by scanner name, with `{x, y}` in metres, plus a toggle for `CONF_TRILAT_ENABLED`.
  - **Submit without Save:** re-renders a preview table with one row per scanner: name, area, floor, "placed/unplaced", and a per-floor count with a warning when a floor has fewer than 3 placed scanners ("trilateration unavailable on floor X").
  - **Save logic** (new, not calibration2's):
    - Start from the existing dict.
    - Resolve rows by name to a current scanner. Rows that no longer exist are ignored, so no KeyError.
    - Validate finite floats with `vol`, and return form `errors` on failure instead of raising.
    - Store `{address: {"x", "y", "unique_id"}}`.
    - **Never drop entries** for scanners that are offline or unknown.
    - An explicit empty value (`null`) deletes an entry.
- **One global frame** across floors. Only floor_id gates anchors. Per-floor origins are deferred.
- **Rejected:** per-scanner RestoreNumber x/y entities (clutter, plus restore-dump loss, number.py:140-145), MDS, and the "walk" calibration services.

### 3.6 Floors

Same-floor anchors only, as in §3.3. No z is used. Floor gating depends on the existing area winner, so a wrong floor near stairs produces a wrong-floor fix or no fix. This is documented.

### 3.7 Outputs and entities

**`BermudaSensorPosition`**, in sensor.py. It is created in `device_new` (sensor.py:71-79) only when `CONF_TRILAT_ENABLED` is on.
- unique_id `{device.unique_id}_position`.
- `_attr_entity_registry_enabled_default = False`, via an explicit override. The name-based default at sensor.py:211-213 would already give False, but that rule should not be relied on.
- Translation key `position`, with an English string only.
- State is `position_accuracy` in m (device_class DISTANCE, rounded to 0.5 m) and `None` when the status is not ok or collinear. No state_class.
- Attributes: `x`, `y` (0.1 m), `floor_id`, `anchors`, `method`, `status`.
- `_unrecorded_attributes = {"x", "y", "anchors"}` by default. This is open question 3.
- Publishing goes through a new `_position_ratelimit()` on the entity. It publishes on any of:
  - the fix moved by more than max(TRILAT_DEADBAND_M, accuracy/2),
  - the status changed,
  - `bermuda_update_interval` elapsed and the value changed.

  It never touches `_cached_ratelimit`, whose `interval=` argument mutates shared state (entity.py:64-65).

No position data is added to existing, default-enabled entities, to avoid new attribute rows. The device tracker is unchanged.

**Diagnostics.**
- `dump_devices` picks up the new plain attributes through `to_dict`.
- With `redact=True`, the new `position_*` floats are removed (or rounded to None) in `service_dump_devices`, because `redact_data` does not touch floats.
- diagnostics.py gains a `trilateration` section: enabled, placed-scanners-per-floor counts, the last step duration, and a status histogram across devices. Coordinates are **not** included when redacted.

### 3.8 Interplay with area selection

None. `_refresh_area_by_min_distance` and `apply_scanner_selection` are untouched, and `area_selection.py` is not extracted in the MVP. Position reads the area result; area never reads position.

### 3.9 Dependencies decision

- Manifest `requirements` stays `[]`: no numpy, no scipy, no sklearn.
- No ndarrays are ever stored on BermudaDevice or BermudaAdvert (bermuda_device.py:879).
- If numpy is ever justified, it is imported at module top and declared unpinned. That needs a separate maintainer decision.

---

## 4. Phased roadmap

### Phase 0: prerequisites (no user-visible trilateration)

**P0.1 Design RFC upstream** (the user or maintainer posts it; I did not). It proposes superseding origin/agittins-trilat (e598d2a) with this plan and asks for buy-in. **Size:** S.

**P0.2 Separate tiny PR: fix sensor.py:405.** Replace `hasattr(devscanner, "source")` with `devscanner is not None`.
- Test: tests/test_sensor.py asserts that the per-scanner range sensor attributes are populated.
- **Size:** S.

**P0.3 `BermudaDevice.freshest_adverts_by_scanner(max_age, nowstamp, min_history=3)`.**
- File: bermuda_device.py.
- Optionally reimplement `get_scanner` on top of it, with no behaviour change.
- Tests in tests/test_bermuda_device.py:
  - a metadevice with two adverts for one scanner returns the freshest;
  - a fresh advert with fewer than 3 history entries loses to a smoothed sibling;
  - the age filter is applied;
  - a USB-style stamp at now−4 s is kept at max_age 6.
- **Acceptance:** existing tests pass, and the new tests pass.
- **Size:** S.

**P0.4 Offline evaluation harness** `scripts/trilat_eval.py`. This is dev tooling; it is not imported by the integration and not shipped in the HACS zip path.
- **Inputs:**
  - repeated `bermuda.dump_devices` JSON captures (unredacted, taken by the user on their own system);
  - a layout YAML with scanner x/y/floor and optional room polygons;
  - a ground-truth log of `{timestamp, device, x, y, room}`.
- **Outputs:**
  - median and p90 error in metres for centroid vs LM, and for `rssi_distance` vs the geometric mean of `hist_distance`;
  - room correctness of position (using polygons) vs the recorded Bermuda `area_id`.
- It reuses `trilateration.py` once P1 lands. Build it with P1.
- **Size:** M.

### Phase 1 (PR1): solver only, no user-visible change

- **Files:** new custom_components/bermuda/trilateration.py (§3.4). Remove nothing else.
- **Tests:** new tests/test_trilateration.py. Use seeded `random.Random(seed)`, no numpy, and keep each test under 1 s.
  - Exact recovery with noise-free ranges in a 4-corner 12×10 m layout: LM is within 0.05 m, and the centroid lies inside the hull.
  - Log-normal noise (σ = 6 dB, 500 trials): LM median ≤ 2.5 m and centroid p90 ≤ 5 m in the ideal layout. These are regression bars, not accuracy claims.
  - 2 anchors give `insufficient_anchors`; 0 anchors give no exception.
  - Collinear anchors give `collinear` with inflated accuracy, and LM is not attempted.
  - One 10× outlier range: the centroid stays inside the hull, and LM either falls back or stays in the bounding box.
  - Warm start converges in 4 or fewer iterations.
  - d = 0 or a device located exactly on an anchor gives no division by zero.
  - Stale observations (large age) get less weight than fresh ones.
- **Acceptance:** 100% line coverage of trilateration.py, total runtime under 3 s, and hassfest unaffected.
- **Size:** M.

### Phase 2 (PR2): config and plumbing, no entities yet

- **const.py:** the constants listed in §3.2.
- **coordinator.py:**
  - Add `CONF_TRILAT_ENABLED` and `CONF_SCANNER_POSITIONS` to the defaults (after line 259) and to the whitelist tuple (266-276).
  - Add `self._trilat_state` and `self._trilat_anchors`. Rebuild the anchors in `_rebuild_scanner_list` (critic-cited at 1551-1590) and at init.
  - Add `_refresh_positions(nowstamp)`, called right after line 685, with timing and a `_LOGGER_SPAM_LESS` warning.
  - In `service_dump_devices`, strip the `position_*` fields when `redact` is set.
- **positioning.py:** new (§3.2, §3.3).
- **bermuda_device.py:** the position attributes, initialised to None.
- **config_flow.py:** the `trilat_positions` step (§3.5), plus menu entry and strings in translations/en.json.
- **diagnostics.py:** the `trilateration` section.
- **Tests:**
  - tests/test_coordinator.py: the options are whitelisted. A test asserts that both keys reach `coordinator.options`, guarding against the silent-ignore regression.
  - tests/test_coordinator.py: the step is a no-op when disabled, or when enabled with no positions.
  - tests/test_positioning.py, using SimpleNamespace stand-ins as in tests/test_area_max_radius.py:13-51:
    - one observation per scanner for a metadevice;
    - anchors on another floor are excluded;
    - max_radius is respected;
    - an unplaced scanner is skipped;
    - `unique_id` fallback: after a scanner's address changes, its position still resolves.
  - tests/test_config_flow.py:
    - Submit shows the preview and does not save;
    - Save merges and keeps the entry of an offline scanner;
    - a non-numeric value produces a form error and no exception;
    - a deleted row causes no KeyError;
    - a per-floor warning appears when fewer than 3 scanners are placed.
  - tests/test_dump_devices_auth.py, or a new test: JSON round-trip with a positioned device; `redact=True` removes the coordinates.
  - tests/test_init.py: `bermuda.reload_code` still works with the new modules imported from the coordinator.
- **Acceptance:**
  - With the flag off, behaviour and entity set are identical to main.
  - With the flag on and 3 or more positioned same-floor scanners, the device attributes populate in dump_devices.
  - The step takes under 50 ms in the test harness with 50 synthetic devices × 10 scanners.
- **Size:** L.

### Phase 3 (PR3): entity and docs

- **sensor.py:**
  - `BermudaSensorPosition` (§3.7).
  - Its creation in `device_new`, gated on the flag.
  - The `_position_ratelimit` helper, either in sensor.py or as a small mixin in entity.py.
- **Disable path:** when the flag is off at setup, remove any existing `_position` entity-registry entries for this config entry, so the entities don't sit orphaned as "unavailable".
- **README:**
  - experimental caveats (accuracy, the minimum of 3 same-floor scanners, calibrate RSSI offsets first);
  - a recipe for ha-floorplan and picture-elements with card-mod, using `state_attr(..., 'x')`;
  - a recorder exclude snippet;
  - how to collect ground truth (P0.4).
- **Tests** in tests/test_sensor.py:
  - the entity exists only when enabled and is disabled by default;
  - state None with status `insufficient_anchors`;
  - the deadband suppresses a 0.2 m move and publishes a 1 m move;
  - a status change publishes immediately;
  - disabling the flag and reloading removes the registry entries.
- **Acceptance:**
  - no new default-enabled entities;
  - no state_class;
  - all tests pass;
  - a manual smoke test on a real install shows a plausible dot.
- **Size:** M.

### Phase 4 (later; each item gated on field data from P0.4 and on maintainer agreement)

1. **Calibration assist (highest return).** A "stand here" service or options step. It records the rssi_distance of a device placed at known x/y and fits the global `n` and per-scanner offsets by least squares, writing them into the existing `CONF_RSSI_OFFSETS`. Simulations suggest calibration is worth about 0.85 m median, more than any solver choice. **Size:** M.
2. **Promote LM to the default** for ≥4 anchors, and/or switch the range estimator to the geometric mean of `hist_distance`, if the harness shows a win. **Size:** S.
3. **Per-floor frames or origins.** **Size:** S–M.
4. **Scannerless-room area hint.**
   - First extract `AreaTests` plus the race into area_selection.py, with no behaviour change (coordinator.py:1295-1530).
   - Add optional room polygons.
   - Publish a *separate* "position area" sensor. It still never overrides Area.
   - **Size:** L.
5. **lat/long TrackerEntity.** Only with a named consumer and maintainer sign-off, given #761 / d2b8f37. **Size:** M.

---

## 5. Testing and validation strategy

- **Solver unit tests (P1):** deterministic, seeded synthetic geometries (corners, one scanner per room, linear flat, 3 scanners for 4 rooms, collinear, 2 anchors), with log-normal range noise d·exp(N(0, σ·ln10/(10n))). Also include outlier injection, a per-scanner bias of ±3 dB, and a wrong n (true 2 vs model 3). Assert on regression bars, not absolute claims. Each test stays under 9 s; the target is under 1 s.
- **Adapter tests (P2):** SimpleNamespace devices and adverts covering metadevice duplicates, the rotation overlap, the USB stamp at now−4 s, the floor gate, max_radius, and unique_id fallback.
- **Integration tests (P2/P3):**
  - the options flow end to end;
  - an entry reload with the new options;
  - entity creation gating;
  - dump_devices JSON round-trip and redaction;
  - diagnostics content;
  - `reload_code`.
- **Performance test:** 50 devices × 10 scanners, with the `_refresh_positions` wall time under 50 ms asserted loosely (×5 margin for CI).
- **Ground-truth collection for users (P0.4):**
  1. The user enters scanner positions.
  2. They stand at about 10 marked points per floor for 60 s each, logging `{t, x, y, room}` (via an `input_text` plus an automation, or by hand).
  3. They run `bermuda.dump_devices` every 5 s, either with an automation that writes the response to a file or via the dev tools.
  4. `scripts/trilat_eval.py` reports metres error, room correctness vs the Bermuda Area, and calibration of the reported accuracy (the fraction of truth inside the accuracy radius; target about 68%).
- **Graduation gate (experimental to documented feature):** at least 3 real homes show:
  - median ≤ 3 m;
  - an accuracy radius covering truth 50–80% of the time;
  - room correctness ≥ the current Area sensor minus 2 percentage points;
  - no measurable increase in update-cycle overruns.

---

## 6. Risks and mitigations

| Risk | Mitigation |
|---|---|
| Users trust a steady dot that is wrong by 2–5 m. | The state *is* the accuracy. The EMA is display-only. The README states the numbers. Entities are disabled by default and the flag is off by default. |
| Too few scanners, or a collinear layout. | Per-floor warnings in the options step, plus the `insufficient_anchors` and `collinear` statuses. The centroid cannot mirror-flip. |
| Short-biased, rate-dependent smoothing (about 2 dB relative bias between busy and quiet proxies). | Mostly cancels in the log and centroid weights. The harness evaluates the geometric-mean alternative. |
| MAC rotation steps the fix. | The `min_history` preference in `freshest_adverts_by_scanner`, plus the 0.5 weight multiplier. |
| USB/BlueZ scanners flicker in and out of the set. | A 6 s cap, above the synthetic −3 s stamp, and a 0.5 weight. |
| Stair or floor misassignment. | Inherits Area's floor. Documented. EMA reset on floor change. |
| Event-loop latency on slow hosts. | Centroid by default, solve only on new stamps, a 10-iteration cap on LM, a timing warning. |
| Scanner positions orphaned by MAC churn. | Store `unique_id` alongside the address and fall back to matching it. The save logic never drops entries. |
| Options saves reload the entry and reset smoothing. | Preview on Submit, so users iterate without saving. |
| Recorder growth. | One disabled-by-default entity per device, a deadband, no state_class, unrecorded x/y attributes, a documented exclude snippet. |
| Privacy (house layout). | Explicit stripping of coordinates on redact, since `redact_data` does not cover floats (coordinator.py:1762-1796). Diagnostics carry counts only. |
| New options silently ignored (whitelist at coordinator.py:266-276). | A dedicated test. |
| Maintainer bandwidth: PRs stall (max-radius took about 3.5 months, per the critic). | Small, independently mergeable PRs. The RFC comes first. |
| Orphaned entities after the flag is disabled. | Explicit registry cleanup, plus a test. |

---

## 7. Resolved debates

1. **Where to insert the step.** A1 said before line 685; A2, A3 and both critics said after it. **Decision: after coordinator.py:685.** Floor gating needs `area_advert` and floor from `apply_scanner_selection` (bermuda_device.py:667-697), and position never drives area in scope.
2. **Range input.** The options were `rssi_distance` (A1, A3, critic 1), a raw dB window (A2), or the geometric mean of `hist_distance` (critic 2). **Decision: `rssi_distance` in the MVP.**
   - The measured position cost of the bias is small, and smoothed input was better on walking median.
   - Only about one sample per cycle exists (critic-verified coordinator.py:769-779).
   - It keeps consistency with Area and Distance, and needs no new code.
   - The geometric mean of `hist_distance` (equivalent to a dB mean, reusing the calibration path at bermuda_advert.py:299-310) goes in the harness and is promoted on evidence.
   - Raw `hist_rssi` is rejected because it lacks the offset (bermuda_advert.py:206) and would duplicate the calibration formula.
   - It is not user-configurable.
3. **Solver.** A2 proposed a robust MAP, A1 and A3 weighted LM, critic 1 the centroid, critic 2 LM. **Decision: centroid by default, with log-domain LM built but gated** (≥4 anchors, non-collinear, accepted only if it improves the cost inside the bounds). The default flips on field data. Negative information, multi-start, chi² gating and the Kalman prior are dropped, because they showed no measured benefit and each adds tuning knobs.
4. **Temporal filter.** A1 and A2 proposed Kalman or alpha-beta. **Decision: a display-only EMA**, because the error is bias-dominated.
5. **z and floors.** A3 wanted derived z. **Decision: same-floor gating, no z.**
6. **MDS and auto-layout.** **Decision: dropped.** Scanner-to-scanner data could only ever feed calibration (Phase 4.1).
7. **Entity shape and rate limiting.** A1 wanted X/Y MEASUREMENT sensors with `_cached_ratelimit`; A3 wanted X/Y/Z sensors with a deadband; critic 1 wanted a single sensor with attributes. **Decision: a single disabled-by-default Position sensor** (state = accuracy, x/y as attributes), no state_class, and a new Euclidean deadband limiter. This gives fewer entities and fewer recorder rows, and floorplan cards can read attributes.
8. **lat/long TrackerEntity.** A3 put it in P2. **Decision: deferred (Phase 4.5)**, given the deliberate BaseScannerEntity choice (device_tracker.py:63-73) and the #761 regression history.
9. **Position-driven area.** A1 and A3 put it in P3. **Decision: never override Area.** At most, a separate hint sensor for scannerless rooms (Phase 4.4), per the room-correctness simulation.
10. **area_selection.py extraction as P0.** **Decision: deferred** until Phase 4.4. The MVP needs only `freshest_adverts_by_scanner`.
11. **numpy.** Stances ranged from "pinned fallback" to "lazy import". **Decision: none.** A lazy import is harmful (event-loop import), and ndarrays break `to_dict` (bermuda_device.py:879).
12. **Options-flow save logic.** **Decision: copy calibration2's UI, not its save logic.** Merge, validate, keep offline scanners, no KeyError (config_flow.py:474-486).
13. **Position keying.** **Decision: key by `address` (consistent with `CONF_RSSI_OFFSETS`) and store `unique_id`,** with fallback resolution. Whether to migrate `rssi_offsets` the same way is a separate question (§8).
14. **Freshness cap.** A1 and A3 proposed 10 s (AREA_MAX_AD_AGE); critic 1 proposed about 3 s. **Decision: 6 s plus age-inflated weights.** A 3 s cap would exclude every USB scanner (bermuda_advert.py:187).
15. **"HA-free tests."** **Decision:** the module has no HA imports, but its tests run under the existing pytest-HA conftest; they are fast and seeded.
16. **Generic `to_dict` hardening.** **Decision: not needed.** Store primitives only, and add a round-trip test.
17. **RestoreNumber entities vs options flow for coordinates.** **Decision: options flow** (number.py:140-145 restore-loss risk, plus clutter).

---

## 8. Open questions for the maintainer/user

1. **Buy-in and branch.** Does the maintainer accept this scope (informational only, experimental, no dependencies) and agree to close or supersede origin/agittins-trilat?
2. **Entity shape.** Is one Position sensor with x/y attributes acceptable, or do floorplan users specifically want separate X and Y sensor entities?
3. **Position history.** Should x/y be recorded by the recorder (useful for replay and heatmaps, more DB rows), or be in `_unrecorded_attributes` by default (the plan's default)?
4. **Identity migration.** Should `CONF_RSSI_OFFSETS` also gain `unique_id` fallback, so that both per-scanner settings survive source-MAC churn consistently?
5. **Field data.** Can the user or maintainer run the P0.4 ground-truth procedure in at least one real home before PR3 merges? The graduation gate depends on it.
6. **Performance budget.** What is the reference hardware (Pi 4, HA Green, Yellow, x86), and is a step budget of about 50 ms per cycle acceptable?
7. **Phase 4 appetite.** Which, if any, should be pursued after the MVP: the calibration assist (recommended first), the scannerless-room hint with room polygons, or lat/long output?
