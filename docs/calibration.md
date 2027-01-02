# Calibrating Bermuda from spots you have measured

Bermuda turns each scanner's signal strength (RSSI) into a distance. Two
settings control that:

- **Attenuation**: how fast the signal fades with distance, for the whole
  home (Bermuda's default is 3).
- **RSSI offsets**: a per-scanner correction, because some scanners simply
  hear everything a few dB louder or quieter than others (different boards,
  antennas, cases, mounting spots).

Tuning these by hand is slow, and with dozens of scanners it is close to
impossible. The calibration helper does it for you. You stand with your phone
at a few spots you have measured, Bermuda records what every scanner hears,
and then it works out the attenuation and the offsets that best explain what
it heard.

**Do this before the accuracy walkthrough**
([trilateration-walkthrough.md](trilateration-walkthrough.md)). The
walkthrough measures how good the positions are; calibration is what makes
them good. Calibrate first, then measure.

It takes about two minutes per spot. Twenty spots is a good session.

---

## What you need

- Bermuda with **scanner positions** entered (Bermuda's options, "Trilateration:
  scanner positions"; see the README's
  [Position (trilateration)](../README.md#position-trilateration) section).
  Calibration compares what each scanner heard with
  how far away it really was, so it only works for scanners that have a
  position. Scanners without a position are listed in the results and left
  alone.
- The phone (or watch, or tag) you carry. Bermuda must be tracking it.
- A tape or laser measure and your floor plan, the same as for the scanner
  positions.
- An **administrator** login in Home Assistant. The calibration actions
  change Bermuda's options and know your home's layout, so only admins (and
  your own scripts and automations) can use them.

## Step 1: pick your spots

Use the same corner (origin) and the same x/y directions you used for the
scanner positions.

- Spread the spots over every floor that has placed scanners. Around 5 to 10
  per floor is plenty; more is better.
- Mix near and far: some spots about 1 m from a scanner, some in the middle
  of rooms, some at the far end of the floor. The helper learns the
  attenuation from how the signal changes **with distance**, so spots that
  are all the same distance from everything teach it nothing.
- Try to get every scanner heard at **two or more** spots. A scanner heard at
  only one spot still gets an offset, but a less certain one (the results
  tell you which scanners these are).
- You can reuse the spots from the accuracy walkthrough. It's even easier if
  you mark them with tape on the floor.

## Step 2: capture each spot

Stand at the spot, holding the phone the way you normally carry it, and call
**Bermuda: Calibration: capture a spot** (`bermuda.calibration_capture`):

```yaml
action: bermuda.calibration_capture
data:
  device: 0123456789abcdef0123456789abcdef   # pick your phone in the UI
  x: 3.2
  y: 4.5
  floor: first_floor       # the floor id or its name
  duration_s: 60           # optional, default 60
  label: sofa              # optional
```

- `device` is chosen from a list in the UI. In YAML you can also give the
  device's Bermuda address (the MAC address, or the IRK / iBeacon id it
  shows in Bermuda).
- `floor` is required when every placed scanner is in an area with a floor.
  Leave it out for a spot among scanners whose areas have no floor (say an
  outdoor area or an outbuilding): those scanners pair only with floorless spots,
  the same way positioning uses them.
- **Stand still** for the whole `duration_s`. The action finishes when the
  time is up and shows a summary: how many readings each scanner gave, and
  whether each scanner has a position and is on the same floor. (With
  `wait: false` it returns at once instead; the capture carries on, and
  **Calibration: status** shows it.)
- Walk to the next spot and repeat.

Captured spots are saved and survive restarts and Bermuda reloads, so you can
capture a few spots today and a few more next week. (If Bermuda reloads in the
middle of a capture, that one capture is lost and the action tells you so;
just capture that spot again.)

If a spot can't be written to disk (for example the disk is full), the
summary says `persisted: false` with a warning. The spot can still be used
for a solve, and Bermuda keeps trying to save it every minute;
**Calibration: status** shows `persisted: true` again once it worked.

### A script for capturing

A script per spot means one tap on your phone instead of typing numbers. This
one announces when to move on:

```yaml
script:
  calibrate_sofa:
    alias: "Calibrate: sofa"
    sequence:
      - action: bermuda.calibration_capture
        data:
          device: 0123456789abcdef0123456789abcdef
          x: 3.2
          y: 4.5
          floor: first_floor
          label: sofa
          duration_s: 60
        response_variable: capture
      - action: notify.mobile_app_my_phone
        data:
          message: >-
            Sofa done: {{ capture.samples }} readings from
            {{ capture.scanners | length }} scanners. Move to the next spot.
```

Or one script that walks you through a list of spots, pausing for you to move
between them:

```yaml
script:
  calibrate_first_floor:
    alias: "Calibrate first floor"
    sequence:
      - repeat:
          for_each:
            - { label: sofa, x: 3.2, y: 4.5 }
            - { label: kitchen island, x: 9.0, y: 7.1 }
            - { label: hallway, x: 6.0, y: 0.8 }
          sequence:
            - action: notify.mobile_app_my_phone
              data:
                message: "Go to {{ repeat.item.label }}. Capturing starts in 20 s."
            - delay: 20
            - action: bermuda.calibration_capture
              data:
                device: 0123456789abcdef0123456789abcdef
                floor: first_floor
                x: "{{ repeat.item.x }}"
                y: "{{ repeat.item.y }}"
                label: "{{ repeat.item.label }}"
      - action: notify.mobile_app_my_phone
        data:
          message: "All spots captured."
```

To check on progress at any time, call **Calibration: status**
(`bermuda.calibration_status`). It lists the saved spots (with an `id` each)
and any capture that is running.

## Step 3: solve

Call **Calibration: solve** (`bermuda.calibration_solve`) with nothing
selected. It changes nothing yet; it shows what it would do:

- `attenuation`: the current value and the proposed one.
- `scanners`: for each scanner that was heard, its current and proposed
  offset, how many spots and readings it had, and how well the new values
  fit it (`residual_rms_db`: typically 2 to 5 dB; a scanner much worse than
  the others may have a wrong position, or may be behind something metal).
- `scanners_without_data`: placed scanners that never heard the phone at a
  usable spot. They keep their current offsets. Capture a spot or two near
  them.
- `unplaced_scanners`: scanners that heard the phone but have no position.
  They are ignored.
- `position_error`: the heart of it. Bermuda re-calculates the position of
  every captured spot with the current settings and with the proposed ones,
  and tells you how far off it would have been (median, mean and worst, in
  metres):
  - `current`: with today's settings;
  - `proposed`: with the new settings, on the same spots it learned from
    (this is optimistic);
  - `proposed_cross_validated`: each spot worked out with settings learned
    **without** that spot. This is the honest estimate of how much better
    things get at places you did not capture.
- `common_shift_db` and `warnings`: see below.

If `proposed_cross_validated` is clearly better than `current`, apply it:

```yaml
action: bermuda.calibration_solve
data:
  apply: true
```

This saves the new attenuation and offsets into Bermuda's options, exactly as
if you had typed them into the options yourself, and Bermuda reloads. Only the
scanners that had data get new offsets; every other scanner, including ones
that are offline right now, keeps the offset it had. You can still edit the
offsets by hand afterwards in Bermuda's options ("Calibration 2: Scanner RSSI
Offsets").

Then do the [accuracy walkthrough](trilateration-walkthrough.md) to see how
well it works in practice.

### Options

- `fit_attenuation` (default on): turn off to keep the current attenuation and
  only fit the offsets. One spot is then enough.

Only scanners on the same floor as each spot are used, always. Scanner
positions have no height, so Bermuda cannot tell how far a spot upstairs is
from a scanner downstairs (one right below it would count as half a metre),
and floors and ceilings weaken the signal far more than the same distance of
open air. Such a pair would push that floor's loss into the scanner's offset,
which then skews its same-floor distances too, and make Bermuda think the
signal fades faster everywhere. Bermuda's position estimate only uses scanners
on the device's own floor anyway. The result counts the pairs left out this
way under `excluded_pairs.other_floor`, with a warning. (Earlier builds had a
`same_floor_only` option to turn this off; it is gone.)

### Starting over

**Calibration: clear** (`bermuda.calibration_clear`) deletes all saved spots,
or only the one whose id you give as `capture_id` (the `id` from the status). Clear and re-capture
after moving or replacing scanners.

---

## Good to know

**The offsets and your phone's "reference power" trade off.** Bermuda works
out distance from the phone's signal strength at 1 m (its *ref power*: the
global one in the options, or the phone's own one if you set it) minus the
scanner's offset. Calibration cannot tell "every scanner hears 4 dB quiet"
apart from "this phone is 4 dB quieter than its ref power says", because both
give exactly the same distances. It keeps your phone's ref power as it is and
puts everything into the offsets. If every offset moves by about the same
amount, `common_shift_db` shows it and there is a warning: it most likely
means the phone's ref power is off by that much. That is fine for the phone
you calibrated with, but it also shifts the distances of every other device.
If you mostly care about other devices too, you can instead change the
phone's own ref power by that amount (the "Calibration Ref Power at 1m"
setting on the phone's Bermuda device page: a shift of +4 dB in the offsets
means a ref power 4 dB lower) and solve again. The solve always uses the ref
power the phone has now, so the offsets then stay put.

**Calibrate with the device you care about most.** Different phones and tags
transmit at different strengths. Calibrate with the one you carry most.

**What the helper does, in one paragraph.** For each spot and scanner it
takes the middle (median) of the readings, and compares it with the true
distance. It then finds the attenuation and offsets that explain all of those
together best, in a way that ignores the odd spot where a scanner was blocked
(a body, a fridge). Scanners heard at only a few spots are kept close to their
current offsets, relative to how all the other offsets moved, so one unlucky
spot cannot push a scanner far off. The details are in the comments at the top
of `custom_components/bermuda/calibration.py`.
