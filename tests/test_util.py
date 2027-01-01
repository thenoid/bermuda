"""Test util.py in Bermuda."""

from __future__ import annotations

# from homeassistant.core import HomeAssistant

from math import floor

import pytest
import voluptuous as vol

from custom_components.bermuda import util


def test_mac_math_offset():
    assert util.mac_math_offset("aa:bb:cc:dd:ee:ef", 2) == "aa:bb:cc:dd:ee:f1"
    assert util.mac_math_offset("aa:bb:cc:dd:ee:ef", -3) == "aa:bb:cc:dd:ee:ec"
    assert util.mac_math_offset("aa:bb:cc:dd:ee:ff", 2) is None
    assert util.mac_math_offset("clearly_not:a-mac_address", 2) == None
    assert util.mac_math_offset(None, 4) == None


def test_mac_norm():
    assert util.mac_norm("AA:bb:CC:88:Ff:00") == "aa:bb:cc:88:ff:00"
    assert util.mac_norm("Not_exactly-a-MAC:address") == "not_exactly-a-mac:address"
    assert util.mac_norm("aa_bb_CC_dd_ee_ff") == "aa:bb:cc:dd:ee:ff"
    assert util.mac_norm("aa-77-CC-dd-ee-ff") == "aa:77:cc:dd:ee:ff"


def test_mac_explode_formats():
    ex = util.mac_explode_formats("aa:bb:cc:77:ee:ff")
    assert "aa:bb:cc:77:ee:ff" in ex
    assert "aa-bb-cc-77-ee-ff" in ex
    for e in ex:
        assert len(e) in [12, 17]


def test_mac_redact():
    assert util.mac_redact("aa:bb:cc:77:ee:ff", "tEstMe") == "aa::tEstMe::ff"
    assert util.mac_redact("howdy::doody::friend", "PLEASENOE") == "ho::PLEASENOE::nd"


def test_rssi_to_metres():
    assert floor(util.rssi_to_metres(-50, -20, 2)) == 31
    assert floor(util.rssi_to_metres(-80, -20, 2)) == 1000


def test_clean_charbuf():
    assert util.clean_charbuf("a Normal string.") == "a Normal string."
    assert util.clean_charbuf("Broken\000String\000Fixed\000\000\000") == "Broken"


HUGE = 10**400  # an int too large for a float: float() raises OverflowError


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (1, 1.0),
        (-2.5, -2.5),
        ("3.25", 3.25),
        (None, None),
        (True, None),
        (False, None),
        ("abc", None),
        ([1], None),
        (float("nan"), None),
        (float("inf"), None),
        ("-inf", None),
        (HUGE, None),
        (-HUGE, None),
    ],
)
def test_finite_float(value, expected):
    assert util.finite_float(value) == expected


def test_finite_number_is_a_validator_that_never_overflows():
    assert util.finite_number("2") == 2.0
    for bad in (HUGE, True, None, float("nan"), "x"):
        with pytest.raises(vol.Invalid):
            util.finite_number(bad)


def test_there_is_one_finite_float_helper():
    """Every module that needs one uses util's, so they cannot drift apart again."""
    from custom_components.bermuda import (  # noqa: PLC0415
        calibration,
        calibration_capture,
        config_flow,
        coordinator,
        geo,
        history,
        history_wiring,
        positioning,
    )

    for module in (calibration, calibration_capture, config_flow, geo, history, history_wiring, positioning):
        assert module.finite_float is util.finite_float, module.__name__
    for module in (calibration_capture, config_flow, coordinator):
        assert module.finite_number is util.finite_number, module.__name__
    # The validators built on it turn an overflow into a validation error, not an exception.
    with pytest.raises(vol.Invalid):
        config_flow._POSITION_SCHEMA({"x": HUGE, "y": 0})
    assert config_flow.finite_position({"x": HUGE, "y": 0}) is None
    with pytest.raises(vol.Invalid):
        calibration_capture.CAPTURE_SCHEMA({"device": "aa:bb:cc:dd:ee:ff", "x": HUGE, "y": 0})
    # history no longer turns a boolean into 1.0.
    assert history.finite_float(True) is None
