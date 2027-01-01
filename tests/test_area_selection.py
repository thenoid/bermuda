"""
Characterization tests for Area selection (the "closest scanner" race).

These pin the behaviour of ``BermudaDataUpdateCoordinator._refresh_area_by_min_distance``
and its ``AreaTests`` diagnostics exactly as they are, so the logic can be moved
into its own module (and later extended with a floor vote) without any change in
which scanner wins, what the diagnostic text says, or which side effects happen.

Some of the cases below pin behaviour that is arguably surprising (an incumbent is
never re-checked for staleness or max_radius; the result can depend on the order
of ``device.adverts``). That is deliberate: a pure refactor must not change them.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from bluetooth_data_tools import monotonic_time_coarse

from custom_components.bermuda import area_selection
from custom_components.bermuda.bermuda_device import BermudaDevice
from custom_components.bermuda.const import AREA_MAX_AD_AGE, CONF_MAX_RADIUS
from custom_components.bermuda.coordinator import BermudaDataUpdateCoordinator


def _scanner(name="scanner", max_radius=0, last_seen_age=0.0):
    return SimpleNamespace(name=name, max_radius=max_radius, last_seen=monotonic_time_coarse() - last_seen_age)


def _advert(  # noqa: PLR0913
    name,
    area_id,
    distance,
    *,
    age=0.0,
    hist=None,
    scanner=None,
    rssi=-60.0,
    area_name=None,
):
    """
    Build a minimal stand-in for a BermudaAdvert.

    ``age`` is how many seconds old the advert's stamp is. By default the
    history is kept shorter than the historical-test threshold, so decisions
    rest on the distance / percentage tests unless a test supplies ``hist``.
    """
    return SimpleNamespace(
        name=name,
        area_id=area_id,
        area_name=area_name if area_name is not None else area_id,
        rssi_distance=distance,
        rssi=rssi,
        stamp=monotonic_time_coarse() - age,
        hist_distance_by_interval=hist if hist is not None else [distance, distance],
        scanner_device=scanner if scanner is not None else _scanner(name),
    )


def _device(adverts, incumbent=None, diag=None):
    """A device carrying the given adverts (a dict or list) and the given incumbent."""
    if isinstance(adverts, list):
        adverts = {f"key{i}": adv for i, adv in enumerate(adverts)}
    selected = []
    return (
        SimpleNamespace(
            name="test device",
            adverts=adverts,
            area_advert=incumbent,
            diag_area_switch=diag,
            apply_scanner_selection=selected.append,
        ),
        selected,
    )


def _coordinator(global_max_radius=20.0):
    return SimpleNamespace(
        options={CONF_MAX_RADIUS: global_max_radius},
        AreaTests=BermudaDataUpdateCoordinator.AreaTests,
    )


def _race(device, global_max_radius=20.0):
    BermudaDataUpdateCoordinator._refresh_area_by_min_distance(_coordinator(global_max_radius), device)


def _reason(device):
    """Pull the ``reason`` line out of the stored diag text (None if no diag was stored)."""
    if device.diag_area_switch is None:
        return None
    for line in device.diag_area_switch.splitlines():
        if line.startswith("reason|"):
            return line.removeprefix("reason|")
    return "<no reason line>"


# ---------------------------------------------------------------------------
# Closest wins, with no incumbent.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("order", ["near_first", "far_first"])
def test_closest_scanner_wins_from_no_incumbent(order):
    near = _advert("near", "kitchen", 2.0)
    far = _advert("far", "lounge", 5.0)
    device, selected = _device([near, far] if order == "near_first" else [far, near])
    _race(device)
    assert selected == [near]


def test_first_valid_advert_is_an_instawin_with_no_diag():
    """With no incumbent, the first valid advert wins without a test, so no reason/diag is recorded."""
    only = _advert("only", "kitchen", 4.0)
    device, selected = _device([only])
    _race(device)
    assert selected == [only]
    assert device.diag_area_switch is None


def test_no_adverts_and_no_incumbent_applies_none():
    device, selected = _device([])
    _race(device)
    assert selected == [None]
    assert device.diag_area_switch is None


def test_win_by_not_losing_records_diag_text():
    """Far first (instawin), then near beats it outright: the diag text is pinned exactly."""
    far = _advert("far", "lounge", 5.0, scanner=_scanner("far", last_seen_age=2.0), area_name="Lounge")
    near = _advert("near", "kitchen", 2.0, age=1.0, scanner=_scanner("near", last_seen_age=1.0), area_name="Kitchen")
    device, selected = _device([far, near])
    _race(device)
    assert selected == [near]
    assert device.diag_area_switch == (
        "device|test device\n"
        "scannername|farnear\n"
        "areas|LoungeKitchen\n"
        "pcnt_diff|0.857\n"
        "same_area|False\n"
        "last_ad_age|2.00|1.00|\n"
        "this_ad_age|0.00|1.00|\n"
        "distance|5.00|2.00|\n"
        "hist_min_max|00\n"
        "reason|WIN by not losing!\n"
    )


# ---------------------------------------------------------------------------
# Challenger eligibility: stale, max_radius, no distance, no area.
# ---------------------------------------------------------------------------


def test_stale_advert_cannot_win():
    stale_near = _advert("stale near", "kitchen", 1.0, age=AREA_MAX_AD_AGE + 1)
    fresh_far = _advert("fresh far", "lounge", 6.0)
    for order in ([stale_near, fresh_far], [fresh_far, stale_near]):
        device, selected = _device(order)
        _race(device)
        assert selected == [fresh_far]


def test_advert_just_inside_max_age_can_win():
    older_near = _advert("older near", "kitchen", 1.0, age=AREA_MAX_AD_AGE - 1)
    fresh_far = _advert("fresh far", "lounge", 6.0)
    device, selected = _device([fresh_far, older_near])
    _race(device)
    assert selected == [older_near]


def test_only_stale_adverts_apply_none():
    device, selected = _device([_advert("stale", "kitchen", 1.0, age=AREA_MAX_AD_AGE + 5)])
    _race(device)
    assert selected == [None]


def test_global_max_radius_excludes_distant_adverts():
    beyond = _advert("beyond", "kitchen", 12.0)
    device, selected = _device([beyond])
    _race(device, global_max_radius=10.0)
    assert selected == [None]

    within = _advert("within", "kitchen", 9.5)
    device, selected = _device([beyond, within])
    _race(device, global_max_radius=10.0)
    assert selected == [within]


def test_per_scanner_max_radius_can_be_looser_than_global():
    """A non-zero per-scanner max_radius replaces the global one, even when it is larger."""
    wide = _advert("wide", "yard", 25.0, scanner=_scanner("wide", max_radius=30.0))
    device, selected = _device([wide])
    _race(device, global_max_radius=20.0)
    assert selected == [wide]


def test_per_scanner_max_radius_tighter_than_global():
    tight = _advert("tight", "hall", 3.0, scanner=_scanner("tight", max_radius=2.5))
    other = _advert("other", "lounge", 8.0)
    device, selected = _device([tight, other])
    _race(device, global_max_radius=20.0)
    assert selected == [other]


@pytest.mark.parametrize("field", ["rssi_distance", "area_id"])
def test_adverts_without_distance_or_area_are_ignored(field):
    broken = _advert("broken", "kitchen", 1.0)
    setattr(broken, field, None)
    good = _advert("good", "lounge", 7.0)
    for order in ([broken, good], [good, broken]):
        device, selected = _device(order)
        _race(device)
        assert selected == [good]


# ---------------------------------------------------------------------------
# Incumbent handling.
# ---------------------------------------------------------------------------


def test_incumbent_is_kept_when_alone_even_if_stale_or_out_of_range():
    """The incumbent never competes against itself and is never re-validated."""
    incumbent = _advert("inc", "kitchen", 50.0, age=AREA_MAX_AD_AGE + 30)
    device, selected = _device([incumbent], incumbent=incumbent)
    _race(device, global_max_radius=10.0)
    assert selected == [incumbent]
    assert device.diag_area_switch is None


def test_incumbent_not_in_adverts_is_kept_if_nothing_beats_it():
    incumbent = _advert("gone", "kitchen", 3.0)
    device, selected = _device([], incumbent=incumbent)
    _race(device)
    assert selected == [incumbent]


@pytest.mark.parametrize("field", ["rssi_distance", "area_id"])
def test_invalid_incumbent_loses_instantly_without_diag(field):
    incumbent = _advert("inc", "kitchen", 1.0)
    setattr(incumbent, field, None)
    challenger = _advert("chal", "lounge", 9.0)
    device, selected = _device([incumbent, challenger], incumbent=incumbent)
    _race(device)
    assert selected == [challenger]
    assert device.diag_area_switch is None


def test_farther_challenger_cannot_win():
    incumbent = _advert("inc", "kitchen", 3.0)
    challenger = _advert("chal", "lounge", 3.5)
    device, selected = _device([incumbent, challenger], incumbent=incumbent)
    _race(device)
    assert selected == [incumbent]
    assert device.diag_area_switch is None


def test_equal_distance_challenger_in_other_area_loses_on_percentage():
    incumbent = _advert("inc", "kitchen", 3.0)
    challenger = _advert("chal", "lounge", 3.0)
    device, selected = _device([incumbent, challenger], incumbent=incumbent, diag="previous")
    _race(device)
    assert selected == [incumbent]
    # A loss never replaces the stored diag, because the winner did not change.
    assert device.diag_area_switch == "previous"


def test_small_improvement_loses_on_percentage_difference():
    """0.5 m closer out of ~3 m is ~18%, under the 30% outright threshold, with too little history."""
    incumbent = _advert("inc", "kitchen", 3.0)
    challenger = _advert("chal", "lounge", 2.5)
    device, selected = _device([incumbent, challenger], incumbent=incumbent)
    _race(device)
    assert selected == [incumbent]
    assert device.diag_area_switch is None


def test_large_improvement_wins_outright():
    incumbent = _advert("inc", "kitchen", 3.0)
    challenger = _advert("chal", "lounge", 2.0)
    device, selected = _device([incumbent, challenger], incumbent=incumbent)
    _race(device)
    assert selected == [challenger]
    assert _reason(device) == "WIN by not losing!"


def test_percentage_threshold_boundary():
    """pcnt_diff is |a-b| / mean(a,b); just under 0.30 loses, just over wins."""
    # 3.0 vs x such that (3-x)/((3+x)/2) == 0.3  ->  x = 3*1.7/2.3
    incumbent = _advert("inc", "kitchen", 3.0)
    just_under = _advert("under", "lounge", 3.0 * 1.7 / 2.3 + 0.01)
    device, selected = _device([incumbent, just_under], incumbent=incumbent)
    _race(device)
    assert selected == [incumbent]

    just_over = _advert("over", "lounge", 3.0 * 1.7 / 2.3 - 0.01)
    device, selected = _device([incumbent, just_over], incumbent=incumbent)
    _race(device)
    assert selected == [just_over]


# ---------------------------------------------------------------------------
# Same-area freshness rule.
# ---------------------------------------------------------------------------


def test_same_area_newer_and_not_farther_advert_wins():
    incumbent = _advert("inc", "kitchen", 3.0, age=3.0)
    challenger = _advert("chal", "kitchen", 3.0, age=0.0)
    device, selected = _device([incumbent, challenger], incumbent=incumbent)
    _race(device)
    assert selected == [challenger]
    assert _reason(device) == "WIN awarded for same area, newer, closer advert"


def test_same_area_needs_more_than_one_second_newer():
    incumbent = _advert("inc", "kitchen", 3.0, age=1.5)
    challenger = _advert("chal", "kitchen", 2.9, age=1.0)
    device, selected = _device([incumbent, challenger], incumbent=incumbent)
    _race(device)
    # Falls through to the percentage test, which it fails.
    assert selected == [incumbent]


# ---------------------------------------------------------------------------
# Historical (hysteresis) rule.
# ---------------------------------------------------------------------------


def test_historical_min_max_win_below_outright_threshold():
    """~22% closer only wins because its worst recent reading beats the incumbent's best."""
    incumbent = _advert("inc", "kitchen", 3.0, hist=[3.0, 3.1, 3.2, 3.0, 3.3])
    challenger = _advert("chal", "lounge", 2.4, hist=[2.4, 2.5, 2.6, 2.4])
    device, selected = _device([incumbent, challenger], incumbent=incumbent)
    _race(device)
    assert selected == [challenger]
    assert _reason(device) == "WIN on historical min/max"
    assert "hist_min_max|3.00|2.60|" in device.diag_area_switch


def test_historical_overlap_falls_back_to_percentage_loss():
    incumbent = _advert("inc", "kitchen", 3.0, hist=[3.0, 2.5, 3.2, 3.0, 3.3])
    challenger = _advert("chal", "lounge", 2.4, hist=[2.4, 2.5, 2.6, 2.4])
    device, selected = _device([incumbent, challenger], incumbent=incumbent)
    _race(device)
    assert selected == [incumbent]


def test_historical_needs_more_than_three_samples():
    incumbent = _advert("inc", "kitchen", 3.0, hist=[3.0, 3.1, 3.2, 3.0, 3.3])
    challenger = _advert("chal", "lounge", 2.4, hist=[2.4, 2.5, 2.6])
    device, selected = _device([incumbent, challenger], incumbent=incumbent)
    _race(device)
    assert selected == [incumbent]


def test_historical_window_is_first_five_entries():
    """Only the first five history entries count; an old close reading beyond them is ignored."""
    incumbent = _advert("inc", "kitchen", 3.0, hist=[3.0, 3.1, 3.2, 3.0, 3.3, 0.5])
    challenger = _advert("chal", "lounge", 2.4, hist=[2.4, 2.5, 2.6, 2.4, 2.4, 9.9])
    device, selected = _device([incumbent, challenger], incumbent=incumbent)
    _race(device)
    assert selected == [challenger]


def test_historical_needs_pcnt_over_fifteen_percent():
    incumbent = _advert("inc", "kitchen", 3.0, hist=[3.0, 3.0, 3.0, 3.0, 3.0])
    challenger = _advert("chal", "lounge", 2.7, hist=[2.7, 2.7, 2.7, 2.7])  # ~10.5%
    device, selected = _device([incumbent, challenger], incumbent=incumbent)
    _race(device)
    assert selected == [incumbent]


# ---------------------------------------------------------------------------
# Ordering and multi-challenger behaviour.
# ---------------------------------------------------------------------------


def test_result_depends_on_advert_order():
    """
    Every step is a two-way race against the current leader, so dict order matters.

    A=3.0, B=2.5, C=2.2. Order A,B,C: B loses to A (18%), C beats A (31%) -> C.
    Order B,C,A: C loses to B (13%), A is farther -> B.
    """
    a = _advert("A", "area_a", 3.0)
    b = _advert("B", "area_b", 2.5)
    c = _advert("C", "area_c", 2.2)

    device, selected = _device([a, b, c])
    _race(device)
    assert selected == [c]

    device, selected = _device([b, c, a])
    _race(device)
    assert selected == [b]


def test_reason_from_an_earlier_step_persists_through_later_losses():
    """The diag reflects the last comparison that reached the tests, not the final one."""
    incumbent = _advert("inc", "kitchen", 6.0)
    winner = _advert("winner", "lounge", 2.0)
    farther = _advert("farther", "hall", 4.0)
    device, selected = _device([incumbent, winner, farther], incumbent=incumbent)
    _race(device)
    assert selected == [winner]
    assert _reason(device) == "WIN by not losing!"


def test_later_percentage_loss_overwrites_reason_in_diag():
    incumbent = _advert("inc", "kitchen", 6.0)
    winner = _advert("winner", "lounge", 2.0)
    close_second = _advert("second", "hall", 1.9)
    device, selected = _device([incumbent, winner, close_second], incumbent=incumbent)
    _race(device)
    assert selected == [winner]
    assert _reason(device) == "LOSS - failed on percentage_difference"
    assert "scannername|winnersecond" in device.diag_area_switch


# ---------------------------------------------------------------------------
# Metadevices: several adverts (source MACs) from the same scanner.
# ---------------------------------------------------------------------------


def test_metadevice_adverts_from_one_scanner_compete_independently():
    scanner = _scanner("shared")
    old_mac = _advert("old mac", "kitchen", 1.0, age=AREA_MAX_AD_AGE + 2, scanner=scanner)
    new_mac = _advert("new mac", "kitchen", 4.0, scanner=scanner)
    other = _advert("other", "lounge", 5.0)
    device, selected = _device({("old", "shared"): old_mac, ("new", "shared"): new_mac, ("x", "other"): other})
    _race(device)
    assert selected == [new_mac]


def test_metadevice_rotated_mac_takes_over_on_same_area_rule():
    """A freshly rotated MAC on the same scanner replaces the older advert via the same-area rule."""
    scanner = _scanner("shared")
    old_mac = _advert("old mac", "kitchen", 3.0, age=4.0, scanner=scanner)
    new_mac = _advert("new mac", "kitchen", 3.0, scanner=scanner)
    device, selected = _device({("old", "shared"): old_mac, ("new", "shared"): new_mac}, incumbent=old_mac)
    _race(device)
    assert selected == [new_mac]
    assert _reason(device) == "WIN awarded for same area, newer, closer advert"


# ---------------------------------------------------------------------------
# Default options and the all-devices loop.
# ---------------------------------------------------------------------------


def test_missing_max_radius_option_uses_default():
    """With no CONF_MAX_RADIUS in options, DEFAULT_MAX_RADIUS (20 m) applies."""
    coord = SimpleNamespace(options={}, AreaTests=BermudaDataUpdateCoordinator.AreaTests)
    within = _advert("within", "kitchen", 19.0)
    device, selected = _device([within])
    BermudaDataUpdateCoordinator._refresh_area_by_min_distance(coord, device)
    assert selected == [within]

    beyond = _advert("beyond", "kitchen", 21.0)
    device, selected = _device([beyond])
    BermudaDataUpdateCoordinator._refresh_area_by_min_distance(coord, device)
    assert selected == [None]


def test_refresh_areas_only_processes_devices_with_sensors():
    processed = []
    tracked = SimpleNamespace(create_sensor=True)
    untracked = SimpleNamespace(create_sensor=False)
    coord = SimpleNamespace(
        devices={"a": tracked, "b": untracked},
        _refresh_area_by_min_distance=processed.append,
    )
    BermudaDataUpdateCoordinator._refresh_areas_by_min_distance(coord)
    assert processed == [tracked]


# ---------------------------------------------------------------------------
# AreaTests formatting.
# ---------------------------------------------------------------------------


def _filled_tests():
    tests = BermudaDataUpdateCoordinator.AreaTests()
    tests.device = "dev"
    tests.scannername = ("s1", "s2")
    tests.areas = ("A1", "A2")
    tests.pcnt_diff = 0.123456
    tests.same_area = True
    tests.last_ad_age = (1.0, 2.5)
    tests.this_ad_age = (0.25, 0.5)
    tests.distance = (3.0, 2.0)
    tests.hist_min_max = (1.111, 2.222)
    tests.reason = "WIN"
    return tests


def test_area_tests_sensortext_format():
    assert _filled_tests().sensortext() == (
        "device|dev\n"
        "scannername|s1s2\n"
        "areas|A1A2\n"
        "pcnt_diff|0.123\n"
        "same_area|True\n"
        "last_ad_age|1.00|2.50|\n"
        "this_ad_age|0.25|0.50|\n"
        "distance|3.00|2.00|\n"
        "hist_min_max|1.11|2.22|\n"
        "reason|WIN\n"
    )


def test_area_tests_sensortext_truncates_to_255():
    tests = _filled_tests()
    tests.device = "x" * 300
    text = tests.sensortext()
    assert len(text) == 255
    assert text.startswith("device|xxx")


def test_area_tests_str_format():
    assert str(_filled_tests()) == (
        "** device               dev\n"
        "** scannername          s1 s2 \n"
        "** areas                A1 A2 \n"
        "** pcnt_diff            0.123\n"
        "** same_area            True\n"
        "** last_ad_age          1.00 2.50 \n"
        "** this_ad_age          0.25 0.50 \n"
        "** distance             3.00 2.00 \n"
        "** hist_min_max         1.11 2.22 \n"
        "** reason               WIN\n"
    )


def test_area_tests_defaults():
    tests = BermudaDataUpdateCoordinator.AreaTests()
    assert tests.reason is None
    assert tests.sensortext().startswith("device|\nscannername|\nareas|\npcnt_diff|0.000\n")


# ---------------------------------------------------------------------------
# Floor follows the winning scanner's area (through a real BermudaDevice).
# ---------------------------------------------------------------------------

_AREAS = {
    "living": SimpleNamespace(name="Living Room", icon=None, floor_id="first"),
    "theater": SimpleNamespace(name="Theater", icon=None, floor_id="basement"),
}
_FLOORS = {
    "first": SimpleNamespace(name="First Floor", icon=None, level=1),
    "basement": SimpleNamespace(name="Basement", icon=None, level=-1),
}


@pytest.fixture
def real_device():
    coordinator = MagicMock()
    coordinator.options = {}
    coordinator.hass_version_min_2025_4 = True
    device = BermudaDevice(address="AA:BB:CC:DD:EE:FF", coordinator=coordinator)
    device.ar = MagicMock()
    device.ar.async_get_area.side_effect = _AREAS.get
    device.fr = MagicMock()
    device.fr.async_get_floor.side_effect = _FLOORS.get
    device.create_sensor = True
    return device


def test_floor_follows_winning_scanner(real_device):
    living = _advert("living proxy", "living", 2.0, rssi=-62.0)
    theater = _advert("theater proxy", "theater", 4.5, rssi=-75.0)
    real_device.adverts = {("m", "living"): living, ("m", "theater"): theater}

    _race(real_device)

    assert real_device.area_advert is living
    assert (real_device.area_id, real_device.area_name) == ("living", "Living Room")
    assert (real_device.floor_id, real_device.floor_name, real_device.floor_level) == ("first", "First Floor", 1)
    assert real_device.area_distance == 2.0
    assert real_device.area_rssi == -62.0
    assert real_device.diag_area_switch is None  # instawin then a farther challenger: no reason recorded

    # The basement proxy now hears it much closer: area and floor move together.
    theater.rssi_distance = 1.0
    theater.hist_distance_by_interval = [1.0, 1.0]
    theater.stamp = monotonic_time_coarse()
    _race(real_device)

    assert real_device.area_advert is theater
    assert (real_device.area_id, real_device.floor_id, real_device.floor_level) == ("theater", "basement", -1)
    assert real_device.area_distance == 1.0
    assert _reason(real_device) == "WIN by not losing!"


def test_floor_cleared_when_no_scanner_qualifies(real_device):
    living = _advert("living proxy", "living", 2.0)
    real_device.adverts = {("m", "living"): living}
    _race(real_device)
    assert real_device.floor_id == "first"

    # Incumbent drops out of the adverts and nothing else qualifies, but the incumbent is kept.
    real_device.adverts = {}
    _race(real_device)
    assert real_device.area_advert is living
    assert real_device.floor_id == "first"

    # An incumbent whose distance has gone None is "applied", which clears area and floor.
    living.rssi_distance = None
    _race(real_device)
    assert real_device.area_advert is None
    assert (real_device.area_id, real_device.floor_id, real_device.floor_level) == (None, None, None)
    assert real_device.area_distance is None


# ---------------------------------------------------------------------------
# The extracted module and its floor-vote seam.
# ---------------------------------------------------------------------------


def test_coordinator_area_tests_is_the_module_class():
    assert BermudaDataUpdateCoordinator.AreaTests is area_selection.AreaTests


@pytest.mark.parametrize("options", [{}, {CONF_MAX_RADIUS: 5.0}, {"some_future_option": True}])
def test_no_candidate_policy_by_default(options):
    assert area_selection.candidate_policy_for(options) is None


def test_module_entry_point_matches_coordinator_wrapper():
    near = _advert("near", "kitchen", 2.0)
    far = _advert("far", "lounge", 5.0)
    device, selected = _device([far, near])
    area_selection.refresh_area_by_min_distance(device, {CONF_MAX_RADIUS: 20.0})
    assert selected == [near]
    assert _reason(device) == "WIN by not losing!"


def test_explicit_nowstamp_controls_staleness():
    advert = _advert("a", "kitchen", 2.0)
    device, selected = _device([advert])
    area_selection.refresh_area_by_min_distance(device, {}, nowstamp=advert.stamp + AREA_MAX_AD_AGE + 1)
    assert selected == [None]


def test_is_area_candidate():
    now = monotonic_time_coarse()
    assert area_selection.is_area_candidate(_advert("ok", "kitchen", 2.0), 20.0, now)
    assert not area_selection.is_area_candidate(_advert("old", "kitchen", 2.0, age=AREA_MAX_AD_AGE + 1), 20.0, now)
    assert not area_selection.is_area_candidate(_advert("far", "kitchen", 21.0), 20.0, now)
    assert not area_selection.is_area_candidate(_advert("noarea", None, 2.0), 20.0, now)
    assert area_selection.is_area_candidate(_advert("wide", "yard", 25.0, scanner=_scanner(max_radius=30.0)), 20.0, now)


def test_run_area_race_has_no_side_effects():
    incumbent = _advert("inc", "kitchen", 6.0)
    challenger = _advert("chal", "lounge", 2.0)
    device, selected = _device([incumbent, challenger], incumbent=incumbent, diag="previous")
    winner, tests = area_selection.run_area_race(
        device, incumbent, device.adverts.values(), 20.0, monotonic_time_coarse()
    )
    assert winner is challenger
    assert tests.reason == "WIN by not losing!"
    assert selected == []
    assert device.area_advert is incumbent
    assert device.diag_area_switch == "previous"


def test_candidate_policy_seam_can_restrict_candidates_and_drop_incumbent(monkeypatch):
    """
    A policy (eg the wave 2 floor vote) can narrow the race and unseat the incumbent.

    Here the "basement" advert is nearest and is the incumbent, but a policy that
    only allows first-floor adverts makes the first-floor scanner win.
    """
    basement = _advert("basement", "theater", 1.0)
    first_near = _advert("first near", "living", 3.0)
    first_far = _advert("first far", "kitchen", 8.0)
    calls = []

    def first_floor_only(device, incumbent, candidates, max_radius, nowstamp):
        calls.append((incumbent, max_radius))
        on_floor = [a for a in candidates if a.area_id in {"living", "kitchen"}]
        return (None if incumbent not in on_floor else incumbent), on_floor

    monkeypatch.setattr(area_selection, "candidate_policy_for", lambda options: first_floor_only)
    device, selected = _device([basement, first_far, first_near], incumbent=basement)
    area_selection.refresh_area_by_min_distance(device, {CONF_MAX_RADIUS: 15.0})
    assert calls == [(basement, 15.0)]
    assert selected == [first_near]
    assert _reason(device) == "WIN by not losing!"
