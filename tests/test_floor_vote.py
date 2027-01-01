"""
Tests for the floor vote (CONF_FLOOR_VOTE): pick the floor by group evidence first.

The house used here mirrors the reference install that motivated the feature: a
device in the First Floor Living Room (3 proxies in the room, more on the floor)
with the Basement Theater directly below it, where one theater proxy is about
3 m straight down through the floor.
"""

from __future__ import annotations

import random
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.bermuda import area_selection
from custom_components.bermuda.area_selection import (
    FLOOR_VOTE_CYCLES,
    FLOOR_VOTE_REASON,
    NO_FLOOR,
    AreaTests,
    floor_vote_policy,
    score_floors,
)
from custom_components.bermuda.bermuda_device import BermudaDevice
from custom_components.bermuda.coordinator import BermudaDataUpdateCoordinator
from custom_components.bermuda.sensor import BermudaSensorAreaSwitchReason
from custom_components.bermuda.const import (
    AREA_MAX_AD_AGE,
    CONF_FLOOR_VOTE,
    CONF_MAX_RADIUS,
    DOMAIN,
    NAME,
)

from .const import MOCK_CONFIG

NOW = 10_000.0
ON = {CONF_MAX_RADIUS: 20.0, CONF_FLOOR_VOTE: True}
OFF = {CONF_MAX_RADIUS: 20.0}

FLOOR_NAMES = {
    "first": "First Floor",
    "basement": "Basement",
    "garages": "Garages",
    "outside": "Outside",
    "shed": "Shed",
}


def _scanner(name, floor_id, max_radius=0, area_id="area"):
    return SimpleNamespace(
        name=name,
        max_radius=max_radius,
        last_seen=NOW,
        area_id=area_id,
        floor_id=floor_id,
        floor_name=FLOOR_NAMES.get(floor_id),
    )


def _advert(scanner, area_id, distance, *, age=0.0, hist=None):
    """A minimal BermudaAdvert stand-in heard by ``scanner`` (see tests/test_area_selection.py)."""
    return SimpleNamespace(
        name=scanner.name,
        area_id=area_id,
        area_name=area_id,
        rssi_distance=distance,
        rssi=-60.0,
        stamp=NOW - age,
        hist_distance_by_interval=hist if hist is not None else [distance, distance],
        scanner_device=scanner,
    )


def _device(adverts, incumbent=None):
    """A device whose apply_scanner_selection really moves area_advert, so it can run many cycles."""
    device = SimpleNamespace(
        name="test device",
        adverts={f"key{i}": adv for i, adv in enumerate(adverts)},
        area_advert=incumbent,
        diag_area_switch=None,
        selected=[],
    )

    def apply(advert):
        device.selected.append(advert)
        device.area_advert = advert

    device.apply_scanner_selection = apply
    return device


def _refresh(device, options=ON, roster=None):
    area_selection.refresh_area_by_min_distance(device, options, nowstamp=NOW, floor_roster=roster)
    return device.area_advert


def _vote(device):
    """The floor vote's summary text (it is only built when read)."""
    vote = device.diag_floor_vote
    return None if vote is None else str(vote)


def _diag_line(device, name):
    for line in (device.diag_area_switch or "").splitlines():
        if line.startswith(f"{name}|"):
            return line.removeprefix(f"{name}|")
    return None


class House:
    """
    The motivating case. Distances are what each proxy currently reads for a
    device sitting in the First Floor Living Room.
    """

    def __init__(self):
        s = {}
        for name, floor in (
            ("living 1", "first"),
            ("living 2", "first"),
            ("living 3", "first"),
            ("kitchen", "first"),
            ("dining", "first"),
            ("office", "first"),
            ("theater 1", "basement"),
            ("theater 2", "basement"),
            ("gym", "basement"),
            ("rec room", "basement"),
            ("garage 1", "garages"),
            ("garage 2", "garages"),
            ("porch", "outside"),
            ("yard", "outside"),
            ("patio", "outside"),
            ("drive", "outside"),
        ):
            s[name] = _scanner(name, floor)
        self.scanners = s
        self.theater_1 = _advert(s["theater 1"], "theater", 3.0)  # straight down through the floor
        self.living_1 = _advert(s["living 1"], "living", 4.0)
        self.adverts = [
            self.theater_1,
            _advert(s["living 3"], "living", 6.0),
            self.living_1,
            _advert(s["living 2"], "living", 5.0),
            _advert(s["kitchen"], "kitchen", 9.0),
            _advert(s["dining"], "dining", 11.0),
            _advert(s["office"], "office", 14.0),
            _advert(s["theater 2"], "theater", 7.0),
            _advert(s["gym"], "gym", 9.5),
            _advert(s["rec room"], "rec", 10.0),
            _advert(s["garage 1"], "garage", 13.0),
            _advert(s["garage 2"], "garage", 15.0),
            _advert(s["porch"], "porch", 12.0),
            _advert(s["yard"], "yard", 16.0),
            # Outside proxies that have heard this device before, but not lately.
            _advert(s["patio"], "patio", 8.0, age=AREA_MAX_AD_AGE + 30),
            _advert(s["drive"], "drive", 8.0, age=AREA_MAX_AD_AGE + 30),
        ]


# The House's full vote summary with the First Floor chosen. The Garages have only
# 2 proxies, so they are compared with the First Floor on its nearest 2 as well.
HOUSE_VOTE = (
    "First Floor* 4.67 (6/6), Basement 5.42 (4/4), Garages 13.80 (2/2) [top 2: 13.80 vs 4.40], Outside 14.67 (2/4)"
)


# ---------------------------------------------------------------------------
# The motivating case.
# ---------------------------------------------------------------------------


def test_living_room_above_theater_old_race_picks_theater():
    house = House()
    device = _device(house.adverts)
    assert _refresh(device, OFF) is house.theater_1
    assert getattr(device, "diag_floor_vote", None) is None


def test_living_room_above_theater_floor_vote_picks_living_room():
    house = House()
    device = _device(house.adverts)
    assert _refresh(device, ON) is house.living_1
    assert _vote(device) == (HOUSE_VOTE)
    # The in-floor race ran as usual (living 3, then living 1 beat it), and the
    assert _diag_line(device, "reason") == "WIN by not losing!"
    # diag text ends with the floor scores, cut at the sensor's 255 character limit.
    assert "\nreason|WIN by not losing!\nfloors|First Floor* 4.67 (6/6), Basement 5.42" in device.diag_area_switch
    assert len(device.diag_area_switch) == 255


def test_living_room_above_theater_through_a_real_device():
    """The Floor itself follows: apply_scanner_selection sets the First Floor from the in-floor winner."""
    areas = {
        area: SimpleNamespace(name=area.title(), icon=None, floor_id=floor)
        for area, floor in (
            ("living", "first"),
            ("kitchen", "first"),
            ("dining", "first"),
            ("office", "first"),
            ("theater", "basement"),
            ("gym", "basement"),
            ("rec", "basement"),
            ("garage", "garages"),
            ("porch", "outside"),
            ("yard", "outside"),
            ("patio", "outside"),
            ("drive", "outside"),
        )
    }
    floors = {key: SimpleNamespace(name=name, icon=None, level=i) for i, (key, name) in enumerate(FLOOR_NAMES.items())}
    coordinator = MagicMock()
    coordinator.options = {}
    coordinator.hass_version_min_2025_4 = True
    device = BermudaDevice(address="AA:BB:CC:DD:EE:FF", coordinator=coordinator)
    device.ar = MagicMock()
    device.ar.async_get_area.side_effect = areas.get
    device.fr = MagicMock()
    device.fr.async_get_floor.side_effect = floors.get
    house = House()
    device.adverts = {(f"src{i}", adv.name): adv for i, adv in enumerate(house.adverts)}

    area_selection.refresh_area_by_min_distance(device, OFF, nowstamp=NOW)
    assert (device.area_id, device.floor_id, device.floor_name) == ("theater", "basement", "Basement")

    device.area_advert = None
    device.floor_vote_streak = 0
    area_selection.refresh_area_by_min_distance(device, ON, nowstamp=NOW)
    assert (device.area_id, device.floor_id, device.floor_name) == ("living", "first", "First Floor")
    assert _vote(device).startswith("First Floor* 4.67")
    assert device.floor_vote_challenger is None


def test_incumbent_in_theater_moves_up_after_the_streak_with_a_floor_vote_diag():
    """
    An incumbent on another floor only loses after FLOOR_VOTE_CYCLES winning
    refreshes, and the diag text then explains the floor switch (theater vs
    living room), not an unrelated race between two living room proxies.
    """
    house = House()
    device = _device(house.adverts, incumbent=house.theater_1)
    device.diag_area_switch = "previous"
    for cycle in range(1, FLOOR_VOTE_CYCLES):
        assert _refresh(device) is house.theater_1
        assert _vote(device).endswith(f"; challenger First Floor {cycle}/{FLOOR_VOTE_CYCLES}")
        assert _vote(device).startswith("Basement* 5.42 (4/4), First Floor 4.67 (6/6)")
        assert device.diag_area_switch == "previous"  # no switch, no new diag

    assert _refresh(device) is house.living_1
    assert device.floor_vote_challenger is None
    assert device.floor_vote_streak == 0
    assert (
        device.diag_area_switch
        == (
            "device|test device\n"
            "scannername|theater 1living 1\n"
            "areas|theaterliving\n"
            "pcnt_diff|0.286\n"
            "same_area|False\n"
            "last_ad_age|0.00|0.00|\n"
            "this_ad_age|0.00|0.00|\n"
            "distance|3.00|4.00|\n"
            "hist_min_max|00\n"
            f"reason|{FLOOR_VOTE_REASON}\n"
            "floors|First Floor* 4.67 (6/6), Basement 5.42 (4/4)\n"  # the best two only
        )[:255]
    )
    # The full summary is kept, untruncated, for the diagnostic sensor's attribute.
    assert device.diag_area_switch_floors == (HOUSE_VOTE)

    # Once on the First Floor, the basement proxy can not take it back by itself.
    for _ in range(10):
        assert _refresh(device) is house.living_1
    assert device.floor_vote_challenger is None


def test_floor_switch_diag_with_an_incumbent_that_lost_its_distance():
    house = House()
    house.theater_1.rssi_distance = None
    device = _device(house.adverts, incumbent=house.theater_1)
    assert _refresh(device) is house.living_1  # no heard theater 1: Basement is scored from the rest
    assert _diag_line(device, "reason") == FLOOR_VOTE_REASON
    assert _diag_line(device, "distance") == "inf|4.00|"
    assert _diag_line(device, "pcnt_diff") == "0.000"


def test_incumbent_on_chosen_floor_keeps_its_in_floor_hysteresis():
    """Within the floor the usual race rules still apply: 4.5 m vs a 5 m incumbent is under 30%."""
    house = House()
    living_2 = next(a for a in house.adverts if a.name == "living 2")
    house.living_1.rssi_distance = 4.5
    house.living_1.hist_distance_by_interval = [4.5, 4.5]
    device = _device(house.adverts, incumbent=living_2)
    assert _refresh(device) is living_2
    assert _diag_line(device, "reason") is None


def _theater_pair_only(house):
    """The House with the gym and rec room proxies out of range: they have no adverts for the device."""
    return [a for a in house.adverts if a.name not in ("gym", "rec room")]


def test_basement_heard_only_by_its_theater_pair_without_a_roster_poses_as_a_small_floor():
    """
    Counting scanners from the adverts alone, the 4-proxy Basement heard by its 2
    Theater proxies looks like a 2-proxy floor and (wrongly) wins. This is why the
    coordinator passes a roster.
    """
    house = House()
    scores, _ = score_floors(_theater_pair_only(house), 20.0, NOW)
    assert (round(scores["basement"].score, 2), scores["basement"].known) == (4.6, 2)
    assert _refresh(_device(_theater_pair_only(house))) is house.theater_1


def test_basement_heard_only_by_its_theater_pair_loses_with_the_roster():
    house = House()
    roster = area_selection.count_scanners_by_floor(house.scanners.values(), NOW)
    assert roster == {"first": 6, "basement": 4, "garages": 2, "outside": 4}
    scores, _ = score_floors(_theater_pair_only(house), 20.0, NOW, roster)
    # Basement: 3, 7 and a padded min(3 x 3, 20) = 9 -> (9 + 14 + 9) / 6.
    assert (round(scores["basement"].score, 2), scores["basement"].heard, scores["basement"].known) == (5.33, 2, 4)
    assert round(scores["first"].score, 2) == 4.67

    device = _device(_theater_pair_only(house))
    assert _refresh(device, roster=roster) is house.living_1
    assert _vote(device).startswith("First Floor* 4.67 (6/6), Basement 5.33 (2/4)")


def test_device_stuck_in_the_theater_recovers_with_the_roster():
    """From a Theater incumbent, the First Floor takes over after the streak (5.33 x 0.9 > 4.67)."""
    house = House()
    roster = area_selection.count_scanners_by_floor(house.scanners.values(), NOW)
    device = _device(_theater_pair_only(house), incumbent=house.theater_1)
    for _ in range(FLOOR_VOTE_CYCLES - 1):
        assert _refresh(device, roster=roster) is house.theater_1
    assert _refresh(device, roster=roster) is house.living_1
    for _ in range(10):
        assert _refresh(device, roster=roster) is house.living_1


def test_count_scanners_by_floor():
    silent = _scanner("silent", "first")
    silent.last_seen = NOW - area_selection.FLOOR_VOTE_ROSTER_MAX_AGE - 1
    scanners = [
        _scanner("a", "first"),
        _scanner("b", "first"),
        _scanner("c", "basement"),
        _scanner("d", None),  # an area with no floor
        _scanner("e", "first", area_id=None),  # no area: can never win, not counted
        silent,  # offline: would hold its floor back, not counted
    ]
    assert area_selection.count_scanners_by_floor(scanners, NOW) == {"first": 2, "basement": 1, NO_FLOOR: 1}
    assert area_selection.count_scanners_by_floor([], NOW) == {}


def test_roster_never_counts_fewer_scanners_than_have_adverts():
    """A roster that is behind (eg a scanner just came back) can not make a floor smaller than its adverts show."""
    adverts = _floor("first", [4.0, 5.0, 6.0]) + _floor("basement", [3.0], stale=6)
    scores, _ = score_floors(adverts, 20.0, NOW, {"first": 1, "basement": 1})
    assert (scores["first"].known, scores["basement"].known) == (3, 7)
    # Floors the roster knows of but this device has no adverts from are not scored.
    scores, _ = score_floors(adverts, 20.0, NOW, {"garages": 2})
    assert set(scores) == {"first", "basement"}


def test_coordinator_passes_its_floor_roster_to_the_vote():
    house = House()
    scanners = list(house.scanners.values())
    coord = SimpleNamespace(options=dict(ON), _scanners=scanners)
    BermudaDataUpdateCoordinator._update_floor_roster(coord, NOW)
    assert coord._floor_roster == {"first": 6, "basement": 4, "garages": 2, "outside": 4}

    device = _device(_theater_pair_only(house))
    with patch.object(area_selection, "monotonic_time_coarse", return_value=NOW):
        BermudaDataUpdateCoordinator._refresh_area_by_min_distance(coord, device)
    assert device.area_advert is house.living_1

    # With the option off no roster is built, and the old race runs.
    coord.options = dict(OFF)
    BermudaDataUpdateCoordinator._update_floor_roster(coord, NOW)
    assert coord._floor_roster is None
    device = _device(_theater_pair_only(house))
    with patch.object(area_selection, "monotonic_time_coarse", return_value=NOW):
        BermudaDataUpdateCoordinator._refresh_area_by_min_distance(coord, device)
    assert device.area_advert is house.theater_1


# ---------------------------------------------------------------------------
# Scores: floors with unequal scanner counts.
# ---------------------------------------------------------------------------


def _scores(adverts):
    scores, any_floor = score_floors(adverts, 20.0, NOW)
    assert any_floor
    return {key: (round(s.score, 2), s.heard, s.known) for key, s in scores.items()}


def _floor(floor_id, distances, *, stale=0, prefix=None):
    """Adverts for one floor: heard scanners at ``distances`` plus ``stale`` known-but-not-heard ones."""
    prefix = prefix or floor_id
    adverts = [_advert(_scanner(f"{prefix} {i}", floor_id), f"{prefix}{i}", d) for i, d in enumerate(distances)]
    adverts += [
        _advert(_scanner(f"{prefix} stale {i}", floor_id), f"{prefix}s{i}", 2.0, age=AREA_MAX_AD_AGE + 5)
        for i in range(stale)
    ]
    return adverts


def test_small_floor_is_not_penalised_for_scanners_it_does_not_have():
    """The Garages have 2 proxies: scored from those 2, no padding, and they win when both hear it."""
    adverts = _floor("first", [5.0, 6.0, 7.0], stale=9) + _floor("garages", [2.5, 3.5])
    assert _scores(adverts) == {"first": (5.67, 3, 12), "garages": (2.9, 2, 2)}
    device = _device(adverts)
    assert _refresh(device).scanner_device.floor_id == "garages"


def test_one_scanner_floor_scores_its_only_scanner():
    adverts = _floor("first", [4.5, 5.0, 9.0], stale=9) + _floor("shed", [4.0])
    assert _scores(adverts) == {"first": (5.42, 3, 12), "shed": (4.0, 1, 1)}
    assert _refresh(_device(adverts)).scanner_device.floor_id == "shed"


def test_small_floor_is_not_favoured_over_a_nearer_scanner_on_a_big_floor():
    """
    Each floor used to be scored on its own top min(3, known) ranks, so a 2-proxy floor
    was scored on its 2 nearest while a big floor always had its 3rd nearest in the
    mean. Here the Garages' 2.40 beat the First Floor's 3.08 although the nearest proxy
    (1.5 m) is on the First Floor. On the 2 ranks both have it is 2.50 vs 2.40: not the
    10% margin, so the nearest proxy's floor stays.
    """
    adverts = _floor("first", [1.5, 4.0, 6.0], stale=9) + _floor("garages", [2.0, 3.0])
    assert _scores(adverts) == {"first": (3.08, 3, 12), "garages": (2.4, 2, 2)}
    device = _device(adverts)
    assert _refresh(device).rssi_distance == 1.5
    assert _vote(device) == "First Floor* 3.08 (3/12), Garages 2.40 (2/2) [top 2: 2.40 vs 2.50]"
    # With a First Floor incumbent the Garages never build a streak.
    for _ in range(FLOOR_VOTE_CYCLES + 2):
        assert _refresh(device).scanner_device.floor_id == "first"
        assert device.floor_vote_challenger is None


def test_one_scanner_floor_is_compared_on_the_nearest_distance_only():
    """A 1-proxy shed at 2.5 m scored 2.50 against the First Floor's 3.58 and won; 1.5 m is nearer."""
    adverts = _floor("first", [1.5, 5.0, 7.0]) + _floor("shed", [2.5])
    assert _scores(adverts) == {"first": (3.58, 3, 3), "shed": (2.5, 1, 1)}
    assert _refresh(_device(adverts)).scanner_device.floor_id == "first"


def _circle():
    """
    Three floors that beat each other in a circle (found by an adversarial review).

    The Shed (1.7 m) beats the First Floor (2.0 m) on 1 rank, the Garages (1.5 m)
    beat the Shed on 1 rank, and the First Floor (2.0, 2.2 m: 2.08) beats the
    Garages (1.5, 5.0 m: 2.90) on 2 ranks.
    """
    first = [_advert(_scanner(f"first {i}", "first"), f"first{i}", d) for i, d in enumerate((2.0, 2.2, 2.5))]
    shed = [_advert(_scanner("shed", "shed"), "shed", 1.7)]
    garages = [
        _advert(_scanner("garage 1", "garages"), "garage", 1.5),
        _advert(_scanner("garage 2", "garages"), "garage", 5.0),
    ]
    return {"first": first, "shed": shed, "garages": garages}, {"first": 12, "shed": 1, "garages": 2}


def test_floors_that_beat_each_other_in_a_circle():
    floors, roster = _circle()
    scores, _ = score_floors([a for adverts in floors.values() for a in adverts], 20.0, NOW, roster)
    beats = area_selection.beats
    assert beats(scores["shed"], scores["first"])
    assert beats(scores["garages"], scores["shed"])
    assert beats(scores["first"], scores["garages"])
    # Every floor is beaten, so none is a floor to move to, from anywhere.
    for key in floors:
        assert not area_selection.is_unbeaten(scores[key], scores)
        assert area_selection.best_challenger(scores[key], scores) is None


@pytest.mark.parametrize(
    ("incumbent", "expected"),
    [("first", "first"), ("shed", "shed"), ("garages", "garages"), (None, "garages")],
)
def test_floors_that_beat_each_other_in_a_circle_do_not_flap(incumbent, expected):
    """
    Moving to whichever floor beats the current one went round the circle for ever
    (a switch every FLOOR_VOTE_CYCLES refreshes on constant readings). Now the
    current floor is kept; without one, the nearest proxy's floor (the Garages).
    """
    floors, roster = _circle()
    adverts = [a for group in floors.values() for a in group]
    device = _device(adverts, incumbent=floors[incumbent][0] if incumbent else None)
    seen = [_refresh(device, roster=roster).scanner_device.floor_id for _ in range(10 * FLOOR_VOTE_CYCLES)]
    assert seen == [expected] * len(seen)
    assert device.floor_vote_challenger is None


def test_a_beaten_challenger_is_passed_over_for_an_unbeaten_one():
    """
    The Shed beats the First Floor by the most, but the Garages beat the Shed; the
    Garages also beat the First Floor and nothing beats them, so they are the move.
    """
    adverts = _floor("first", [4.0, 4.5, 5.0]) + _floor("shed", [1.8]) + _floor("garages", [1.5, 3.0])
    scores, _ = score_floors(adverts, 20.0, NOW)
    assert area_selection.score_ratio(scores["shed"], scores["first"]) < area_selection.score_ratio(
        scores["garages"], scores["first"]
    )
    assert area_selection.beats(scores["garages"], scores["shed"])
    assert area_selection.best_challenger(scores["first"], scores).key == "garages"


def test_static_readings_change_the_floor_at_most_once():
    """
    Seeded random homes (the reference layout) with constant readings: whatever the
    incumbent, the floor changes at most once and then stays. Cycles among floors of
    different sizes used to make a few of these flap for ever.
    """
    layout = {"first": 12, "basement": 7, "garages": 2, "outside": 6, "shed": 1}
    for seed in range(1500):
        rng = random.Random(seed)
        adverts = []
        for floor_id, count in layout.items():
            for i in range(rng.randint(0, min(count, 4))):
                age = AREA_MAX_AD_AGE + 5 if rng.random() < 0.1 else 0.0
                adverts.append(
                    _advert(_scanner(f"{floor_id} {i}", floor_id), f"{floor_id}{i}", rng.uniform(1.0, 9.0), age=age)
                )
        if not adverts:
            continue
        roster = layout if rng.random() < 0.8 else None
        device = _device(adverts, incumbent=rng.choice([*adverts, None]))
        seen = []
        for _ in range(4 * FLOOR_VOTE_CYCLES + 1):
            advert = _refresh(device, roster=roster)
            seen.append(None if advert is None else advert.scanner_device.floor_id)
        assert sum(a != b for a, b in zip(seen, seen[1:])) <= 1, (seed, seen)


class BigAndSmall:
    """
    The reference install's First Floor (12 proxies) next to its Garages (2 proxies),
    with the floor roster the coordinator would pass.
    """

    def __init__(self, first, garages):
        self.first = _floor("first", first, stale=12 - len(first))
        self.garages = _floor("garages", garages)
        self.adverts = self.first + self.garages
        scanners = [advert.scanner_device for advert in self.adverts]
        self.roster = area_selection.count_scanners_by_floor(scanners, NOW)
        assert self.roster == {"first": 12, "garages": 2}


def test_twelve_proxy_floor_next_to_a_two_proxy_floor():
    """
    A device in a First Floor room against the garage wall: nearest proxy 1.8 m on the
    First Floor, the Garages' two at 2.2 and 3.5 m through the wall. The old scores
    (First 3.40 on 3 ranks, Garages 2.72 on 2) put it in the Garages; compared on 2
    ranks it is 2.88 vs 2.72, inside the margin.
    """
    house = BigAndSmall([1.8, 4.5, 6.0, 8.0, 9.0], [2.2, 3.5])
    scores, _ = score_floors(house.adverts, 20.0, NOW, house.roster)
    assert (round(scores["first"].score, 2), round(scores["garages"].score, 2)) == (3.4, 2.72)
    assert round(area_selection.score_ratio(scores["garages"], scores["first"]), 3) == round(2.72 / 2.88, 3)

    device = _device(house.adverts)
    assert _refresh(device, roster=house.roster).rssi_distance == 1.8
    for _ in range(FLOOR_VOTE_CYCLES + 2):
        assert _refresh(device, roster=house.roster).scanner_device.floor_id == "first"


def test_twelve_proxy_floor_next_to_a_two_proxy_floor_device_in_the_garage():
    """The small floor is still not penalised for proxies it does not have: in the garage, it wins."""
    house = BigAndSmall([3.5, 5.0, 6.0], [1.5, 3.0])
    device = _device(house.adverts)
    assert _refresh(device, roster=house.roster).scanner_device.floor_id == "garages"

    # From a First Floor incumbent (say, walking in from the house) after the streak.
    device = _device(house.adverts, incumbent=house.first[0])
    for cycle in range(1, FLOOR_VOTE_CYCLES):
        assert _refresh(device, roster=house.roster) is house.first[0]
        assert (device.floor_vote_challenger, device.floor_vote_streak) == ("garages", cycle)
    assert _refresh(device, roster=house.roster).scanner_device.floor_id == "garages"


def test_floor_vote_text_is_only_built_when_read():
    """Refreshing does not format the summary; a recorded switch and str() do."""
    house = House()
    device = _device(house.adverts, incumbent=house.living_1)
    with patch.object(
        area_selection.FloorVote, "summary", autospec=True, side_effect=area_selection.FloorVote.summary
    ) as summary:
        for _ in range(20):
            _refresh(device)
        summary.assert_not_called()
        assert isinstance(device.diag_floor_vote, area_selection.FloorVote)

        device = _device(house.adverts, incumbent=house.theater_1)
        for _ in range(FLOOR_VOTE_CYCLES):
            _refresh(device)
        assert device.area_advert is house.living_1
        assert summary.call_count == 2  # the switch: the floors line and the full attribute
    assert device.diag_area_switch_floors == HOUSE_VOTE


def test_dump_devices_shows_the_floor_vote_as_text():
    coordinator = MagicMock()
    coordinator.options = {}
    device = BermudaDevice(address="AA:BB:CC:DD:EE:FF", coordinator=coordinator)
    house = House()
    device.diag_floor_vote = area_selection.FloorVote(score_floors(house.adverts, 20.0, NOW)[0], "first")
    assert device.to_dict()["diag_floor_vote"] == HOUSE_VOTE


def test_big_floor_heard_by_one_scanner_is_padded():
    """The theater case in isolation: 1 of 7 basement proxies hears it, so the missing two are padded."""
    adverts = _floor("first", [4.0, 5.0, 6.0], stale=9) + _floor("basement", [3.0], stale=6)
    assert _scores(adverts) == {"first": (4.67, 3, 12), "basement": (6.0, 1, 7)}


def test_missing_slot_is_capped_by_max_radius_but_never_nearer_than_a_heard_scanner():
    wide = _scanner("wide", "outside", max_radius=30.0)
    adverts = [*_floor("outside", [8.0], stale=4), _advert(wide, "lawn", 19.0)]
    scores, _ = score_floors(adverts, 20.0, NOW)
    # min(3 x 8, 20) = 20 for the third slot.
    assert round(scores["outside"].score, 2) == round((3 * 8 + 2 * 19 + 20) / 6, 2)
    scores, _ = score_floors(adverts, 15.0, NOW)  # cap 15, but the farthest heard is 19 (wide scanner)
    assert round(scores["outside"].score, 2) == round((3 * 8 + 2 * 19 + 19) / 6, 2)


def test_sparse_outside_group_still_wins_near_one_of_its_scanners():
    """A device in the yard near one Outside proxy beats the house proxies reading it through a wall."""
    adverts = _floor("first", [8.0, 9.0, 12.0], stale=9) + _floor("outside", [3.0, 10.0], stale=4)
    assert _scores(adverts) == {"first": (9.0, 3, 12), "outside": (6.5, 2, 6)}
    assert _refresh(_device(adverts)).scanner_device.floor_id == "outside"


def test_out_of_radius_and_arealess_adverts():
    wide = _scanner("wide", "first", max_radius=30.0)
    tight = _scanner("tight", "first", max_radius=2.0)
    no_area = _scanner("no area", "basement")
    adverts = [
        _advert(wide, "hall", 25.0),  # beyond the global 20 m, but inside its own 30 m
        _advert(tight, "den", 3.0),  # beyond its own 2 m: known, not heard
        _advert(no_area, None, 1.0),  # no area: neither known nor heard
    ]
    scores, any_floor = score_floors(adverts, 20.0, NOW)
    assert any_floor
    assert set(scores) == {"first"}
    assert (scores["first"].heard, scores["first"].known) == (1, 2)
    assert round(scores["first"].score, 2) == 25.0  # pad: max(min(75, 20), 25)


# ---------------------------------------------------------------------------
# Hysteresis on the stairs.
# ---------------------------------------------------------------------------


class Stairs:
    """Three proxies upstairs and three downstairs, with a device on the stairs between them."""

    def __init__(self):
        self.up = [_advert(_scanner(f"up {i}", "first"), f"up{i}", 4.0 + i) for i in range(3)]
        self.down = [_advert(_scanner(f"down {i}", "basement"), f"down{i}", 5.0 + i) for i in range(3)]
        self.adverts = self.up + self.down

    def set(self, up, down):
        for advert, distance in zip(self.up + self.down, up + down, strict=True):
            advert.rssi_distance = distance
            advert.hist_distance_by_interval = [distance, distance]


def test_stair_flapping_is_suppressed():
    stairs = Stairs()
    device = _device(stairs.adverts)
    assert _refresh(device).scanner_device.floor_id == "first"

    # Downstairs is clearly better every other refresh, then upstairs again: the streak
    # never reaches FLOOR_VOTE_CYCLES, so the floor never changes.
    for cycle in range(20):
        if cycle % 2 == 0:
            stairs.set((5.0, 6.0, 7.0), (4.0, 5.0, 6.0))
        else:
            stairs.set((4.0, 5.0, 6.0), (5.0, 6.0, 7.0))
        assert _refresh(device).scanner_device.floor_id == "first"
        assert device.floor_vote_streak == (1 if cycle % 2 == 0 else 0)

    # Downstairs slightly better (under the margin) for a long time: still no change.
    stairs.set((5.0, 6.0, 7.0), (4.7, 5.7, 6.7))
    for _ in range(20):
        assert _refresh(device).scanner_device.floor_id == "first"
        assert device.floor_vote_challenger is None


def test_sustained_challenger_takes_over_after_the_streak():
    stairs = Stairs()
    device = _device(stairs.adverts)
    _refresh(device)
    stairs.set((5.0, 6.0, 7.0), (4.0, 5.0, 6.0))
    for cycle in range(1, FLOOR_VOTE_CYCLES):
        assert _refresh(device).scanner_device.floor_id == "first"
        assert (device.floor_vote_challenger, device.floor_vote_streak) == ("basement", cycle)
    assert _refresh(device) is stairs.down[0]
    assert _diag_line(device, "reason") == FLOOR_VOTE_REASON


def test_two_alternating_challengers_still_unseat_a_floor_they_both_beat():
    """
    The Garages and Outside take turns at being best; both beat the First Floor by
    far more than the margin every time, so the streak counts on and the floor
    changes to that refresh's best.
    """
    up = [_advert(_scanner(f"up {i}", "first"), f"up{i}", 10.0 + i) for i in range(3)]
    garages = [_advert(_scanner(f"garage {i}", "garages"), f"garage{i}", 3.0) for i in range(2)]
    outside = [_advert(_scanner(f"out {i}", "outside"), f"out{i}", 3.0) for i in range(2)]
    device = _device(up + garages + outside, incumbent=up[0])

    def set_distances(cycle):
        g, o = (2.5, 3.0) if cycle % 2 == 0 else (3.0, 2.5)
        for adverts, distance in ((garages, g), (outside, o)):
            for advert in adverts:
                advert.rssi_distance = distance
                advert.hist_distance_by_interval = [distance, distance]

    for cycle in range(FLOOR_VOTE_CYCLES - 1):
        set_distances(cycle)
        assert _refresh(device) is up[0]
        assert device.floor_vote_streak == cycle + 1
        assert device.floor_vote_challenger == ("garages" if cycle % 2 == 0 else "outside")
    set_distances(FLOOR_VOTE_CYCLES - 1)
    best = "garages" if (FLOOR_VOTE_CYCLES - 1) % 2 == 0 else "outside"
    assert _refresh(device).scanner_device.floor_id == best
    assert _diag_line(device, "reason") == FLOOR_VOTE_REASON


def test_floor_with_nothing_heard_any_more_is_held_for_the_streak():
    """
    A missed advert or two on the current floor must not flip the floor: while
    nothing on it is heard it counts as beaten, so it is left only after the streak,
    and meanwhile the race (seeing only that floor's stale adverts) keeps the incumbent.
    """
    stairs = Stairs()
    device = _device(stairs.adverts)
    assert _refresh(device) is stairs.up[0]
    device.diag_area_switch = "previous"
    for advert in stairs.up:
        advert.stamp = NOW - AREA_MAX_AD_AGE - 1
    for cycle in range(1, FLOOR_VOTE_CYCLES):
        assert _refresh(device) is stairs.up[0]
        assert _vote(device) == (
            f"First Floor* -, Basement 5.67 (3/3); challenger Basement {cycle}/{FLOOR_VOTE_CYCLES}"
        )
        assert device.diag_area_switch == "previous"
    assert _refresh(device) is stairs.down[0]
    assert _diag_line(device, "reason") == FLOOR_VOTE_REASON


def test_floor_with_nothing_heard_recovers_when_it_is_heard_again():
    stairs = Stairs()
    device = _device(stairs.adverts)
    _refresh(device)
    for advert in stairs.up:
        advert.stamp = NOW - AREA_MAX_AD_AGE - 1
    for _ in range(FLOOR_VOTE_CYCLES - 1):
        assert _refresh(device) is stairs.up[0]
    for advert in stairs.up:
        advert.stamp = NOW  # heard again: it is the best floor, the streak is gone
    assert _refresh(device) is stairs.up[0]
    assert (device.floor_vote_challenger, device.floor_vote_streak) == (None, 0)


def test_old_race_keeps_a_stale_incumbent_floor_vote_leaves_it_after_the_streak():
    """
    With a single fresh advert, the old race keeps a nearer stale incumbent for
    ever (it is never re-validated); the floor vote holds it for the streak, then
    moves to the floor it can hear.
    """
    theater = _advert(_scanner("theater", "basement"), "theater", 3.0, age=AREA_MAX_AD_AGE + 1)
    living = _advert(_scanner("living", "first"), "living", 4.0)

    device = _device([theater, living], incumbent=theater)
    for _ in range(FLOOR_VOTE_CYCLES + 5):
        assert _refresh(device, OFF) is theater

    device = _device([theater, living], incumbent=theater)
    for _ in range(FLOOR_VOTE_CYCLES - 1):
        assert _refresh(device, ON) is theater
    assert _refresh(device, ON) is living
    assert _vote(device) == "First Floor* 4.00 (1/1)"
    assert _diag_line(device, "reason") == FLOOR_VOTE_REASON


def test_single_fresh_advert_and_no_incumbent():
    living = _advert(_scanner("living", "first"), "living", 4.0)
    device = _device([living])
    assert _refresh(device) is living
    assert _vote(device) == "First Floor* 4.00 (1/1)"
    assert device.diag_area_switch is None  # an instawin records no diag, as before


def test_nothing_heard_keeps_the_incumbent_and_clears_the_vote():
    living = _advert(_scanner("living", "first"), "living", 4.0, age=AREA_MAX_AD_AGE + 1)
    device = _device([living], incumbent=living)
    device.diag_floor_vote = "old"
    device.floor_vote_challenger, device.floor_vote_streak = "basement", 2
    assert _refresh(device) is living
    assert device.diag_floor_vote is None
    assert (device.floor_vote_challenger, device.floor_vote_streak) == (None, 0)


# ---------------------------------------------------------------------------
# Homes without floors, and areas without a floor.
# ---------------------------------------------------------------------------


def _random_floorless_case(seed):
    """A random device, with areas that have no floor at all, as the old race would see it."""
    rng = random.Random(seed)
    adverts = []
    for i in range(rng.randint(0, 6)):
        scanner = _scanner(f"s{i}", None, max_radius=rng.choice([0, 0, 3.0, 30.0]))
        scanner.last_seen = NOW - rng.uniform(0, 5)
        distance = rng.choice([None, rng.uniform(0.5, 25.0)])
        hist = [rng.uniform(0.5, 25.0) for _ in range(rng.randint(0, 6))]
        adverts.append(
            _advert(
                scanner,
                rng.choice([None, "kitchen", "lounge", "hall", f"area{i}"]),
                distance,
                age=rng.choice([0.0, 1.5, AREA_MAX_AD_AGE + 1]),
                hist=hist or [distance or 1.0],
            )
        )
    incumbent = rng.choice([None, *adverts]) if adverts else None
    return _device(adverts, incumbent=incumbent)


def test_home_without_floors_behaves_exactly_as_the_old_race():
    """200 seeded random devices, 3 refreshes each: the option changes nothing without floors."""
    for seed in range(200):
        off, on = _random_floorless_case(seed), _random_floorless_case(seed)
        for _ in range(3):
            _refresh(off, OFF)
            _refresh(on, ON)
        assert [a.name if a else None for a in on.selected] == [a.name if a else None for a in off.selected], seed
        assert on.diag_area_switch == off.diag_area_switch, seed
        assert on.diag_floor_vote is None, seed


def test_areas_without_a_floor_vote_as_one_group():
    """In a home with floors, areas with no floor form a "No floor" group of their own."""
    adverts = _floor("first", [6.0, 7.0, 8.0]) + [
        _advert(_scanner("garden 1", None), "garden", 2.0),
        _advert(_scanner("garden 2", None), "shed", 3.0),
    ]
    assert _scores(adverts) == {"first": (6.67, 3, 3), NO_FLOOR: (2.4, 2, 2)}
    device = _device(adverts)
    assert _refresh(device).name == "garden 1"
    # The First Floor is compared with the 2-proxy group on its nearest 2 too: (3 x 6 + 2 x 7) / 5.
    assert _vote(device) == "No floor* 2.40 (2/2), First Floor 6.67 (3/3) [top 2: 6.40 vs 2.40]"


# ---------------------------------------------------------------------------
# Metadevices: several adverts per scanner.
# ---------------------------------------------------------------------------


def test_metadevice_counts_each_scanner_once():
    """
    A metadevice (iBeacon / IRK) holds one advert per source address per scanner.
    Two rotated addresses heard by the same theater proxy are still one proxy.
    """
    theater_1 = _scanner("theater 1", "basement")
    basement = [
        _advert(theater_1, "theater", 3.2),  # old rotated address
        _advert(theater_1, "theater", 3.0),  # current address
    ] + _floor("basement", [], stale=6)
    first = _floor("first", [4.0, 5.0, 6.0], stale=9)
    adverts = basement + first

    assert _scores(adverts)["basement"] == (6.0, 1, 7)  # not (3.0, 3.2, pad)
    device = _device(adverts)
    device.adverts = {(f"src{i % 2}", adv.name): adv for i, adv in enumerate(adverts)}
    assert _refresh(device).scanner_device.floor_id == "first"
    assert _refresh(device, OFF).scanner_device.floor_id == "first"  # the old race keeps its incumbent
    assert _refresh(_device(adverts), OFF).scanner_device is theater_1  # but from scratch picks theater


# ---------------------------------------------------------------------------
# Wiring: the option, the policy and the diag text.
# ---------------------------------------------------------------------------


def test_candidate_policy_for_floor_vote():
    assert area_selection.candidate_policy_for({CONF_FLOOR_VOTE: True}) is floor_vote_policy
    assert area_selection.candidate_policy_for({CONF_FLOOR_VOTE: False}) is None
    assert area_selection.candidate_policy_for({}) is None


def test_policy_returns_inputs_untouched_without_floors():
    adverts = [_advert(_scanner("a", None), "kitchen", 2.0)]
    device = _device(adverts)
    incumbent, candidates = floor_vote_policy(device, adverts[0], adverts, 20.0, NOW)
    assert incumbent is adverts[0]
    assert candidates == adverts


def test_area_tests_floors_line_is_last_and_omitted_when_empty():
    tests = AreaTests(device="d", reason="WIN by not losing!")
    plain = tests.sensortext()
    assert "floors" not in plain
    assert "floors" not in str(tests)
    tests.floors = "First Floor* 4.67 (3/12)"
    assert tests.sensortext() == plain + "floors|First Floor* 4.67 (3/12)\n"
    assert "floors" in str(tests)
    tests.floors = "x" * 300
    assert tests.sensortext().startswith(plain)
    assert len(tests.sensortext()) == 255


def test_diag_floors_line_survives_long_names_and_the_sensor_shows_the_full_scores():
    """
    With realistic names the 255 character text has no room for the floors line,
    so the full per-floor scores at the switch are the sensor's floor_vote attribute.
    """
    house = House()
    for scanner in house.scanners.values():
        scanner.name = f"{scanner.name.title()} Bluetooth Proxy"
    for advert in house.adverts:
        advert.name = advert.scanner_device.name
        advert.area_name = f"Room {advert.area_id.title()}"
    device = _device(house.adverts, incumbent=house.theater_1)
    device.name = "Rocky iPhone (IRK)"
    for _ in range(FLOOR_VOTE_CYCLES):
        _refresh(device)
    assert device.area_advert is house.living_1
    assert len(device.diag_area_switch) == 255
    assert "floors|" not in device.diag_area_switch
    full = HOUSE_VOTE
    assert device.diag_area_switch_floors == full

    sensor = object.__new__(BermudaSensorAreaSwitchReason)
    sensor._device = SimpleNamespace(
        address="aa:bb",
        address_type=None,
        adverts={},
        diag_area_switch=device.diag_area_switch,
        diag_area_switch_floors=device.diag_area_switch_floors,
    )
    assert sensor.extra_state_attributes == {"current_mac": "aa:bb", "floor_vote": full}
    sensor._device.diag_area_switch_floors = None  # option off: no extra attribute
    assert sensor.extra_state_attributes == {"current_mac": "aa:bb"}


def test_diag_floors_line_keeps_the_chosen_floor_when_it_is_not_in_the_best_two():
    scores = {
        "a": area_selection.FloorScore("a", "A", 1.0, 1, 1),
        "b": area_selection.FloorScore("b", "B", 2.0, 1, 1),
        "c": area_selection.FloorScore("c", "C", 3.0, 1, 1),
    }
    vote = area_selection.FloorVote(scores, "c", challenger="a", streak=1)
    text = vote.summary(limit=2)
    assert text == f"C* 3.00 (1/1), A 1.00 (1/1); challenger A 1/{FLOOR_VOTE_CYCLES}"
    assert str(vote) == f"C* 3.00 (1/1), A 1.00 (1/1), B 2.00 (1/1); challenger A 1/{FLOOR_VOTE_CYCLES}"
    vote = area_selection.FloorVote(scores, "d", "Dungeon", challenger="a", streak=1)
    text = vote.summary(limit=2)
    assert text == f"Dungeon* -, A 1.00 (1/1); challenger A 1/{FLOOR_VOTE_CYCLES}"
    assert str(vote) == f"Dungeon* -, A 1.00 (1/1), B 2.00 (1/1), C 3.00 (1/1); challenger A 1/{FLOOR_VOTE_CYCLES}"


def test_summary_lists_floors_in_the_order_they_compare_with_the_chosen_one():
    """
    Not by each floor's own score: a 2-proxy floor's score is on fewer ranks than a
    12-proxy floor's. Here the Garages (2.40 of their own, but 2.40 vs 2.50 on 2 ranks)
    are the closest rival, and the Basement (2.30 on its 1 heard proxy, padded) is not.
    """
    adverts = _floor("first", [1.5, 4.0, 6.0]) + _floor("garages", [2.0, 3.0]) + _floor("basement", [5.0])
    scores, _ = score_floors(adverts, 20.0, NOW, {"first": 12, "garages": 2, "basement": 7})
    vote = area_selection.FloorVote(scores, "first")
    text = vote.summary(limit=2)
    assert text == "First Floor* 3.08 (3/12), Garages 2.40 (2/2) [top 2: 2.40 vs 2.50]"
    assert str(vote).startswith(text + ", Basement ")


async def test_floor_vote_option_reaches_coordinator(hass: HomeAssistant):
    """The coordinator's options whitelist must not drop CONF_FLOOR_VOTE."""
    config_entry = MockConfigEntry(
        domain=DOMAIN, data=MOCK_CONFIG, options={CONF_FLOOR_VOTE: True}, entry_id="test", title=NAME
    )
    config_entry.add_to_hass(hass)
    await async_setup_component(hass, DOMAIN, {})
    assert config_entry.runtime_data.coordinator.options[CONF_FLOOR_VOTE] is True


async def test_floor_vote_option_defaults_off(hass: HomeAssistant):
    config_entry = MockConfigEntry(domain=DOMAIN, data=MOCK_CONFIG, options={}, entry_id="test", title=NAME)
    config_entry.add_to_hass(hass)
    await async_setup_component(hass, DOMAIN, {})
    assert config_entry.runtime_data.coordinator.options[CONF_FLOOR_VOTE] is False
