"""Tests for geo.py: local metres <-> latitude/longitude, the frame conventions and the option validators."""

from __future__ import annotations

import math
import random

import pytest

from custom_components.bermuda import geo
from custom_components.bermuda.geo import GeoFrame, geo_to_local, local_to_geo, metres_per_degree, resolve_frame

HOME_LAT = 45.0
HOME_LON = 7.0


def _series_per_degree(latitude: float) -> tuple[float, float]:
    """Metres per degree of latitude/longitude from the standard WGS84 series: an independent reference."""
    phi = math.radians(latitude)
    per_lat = 111132.92 - 559.82 * math.cos(2 * phi) + 1.175 * math.cos(4 * phi) - 0.0023 * math.cos(6 * phi)
    per_lon = 111412.84 * math.cos(phi) - 93.5 * math.cos(3 * phi) + 0.118 * math.cos(5 * phi)
    return per_lat, per_lon


@pytest.mark.parametrize("latitude", [0.0, 30.0, 45.0, 51.5, 60.0, -33.9, 70.0])
def test_metres_per_degree_matches_wgs84_series(latitude):
    per_lat, per_lon = metres_per_degree(latitude)
    ref_lat, ref_lon = _series_per_degree(latitude)
    assert per_lat == pytest.approx(ref_lat, abs=0.1)
    assert per_lon == pytest.approx(ref_lon, abs=0.1)


def test_known_values_at_45_degrees():
    per_lat, per_lon = metres_per_degree(45.0)
    assert per_lat == pytest.approx(111131.75, abs=0.1)  # the series gives 111131.745
    assert per_lon == pytest.approx(78847.0, abs=1.0)


def test_ten_metres_north_graph_paper_frame():
    frame = GeoFrame(HOME_LAT, HOME_LON, rotation=0, y_down=False)
    lat, lon = local_to_geo(frame, 0.0, 10.0)
    assert lat == pytest.approx(HOME_LAT + 10 / 111131.75, abs=1e-7)
    assert lon == HOME_LON


def test_ten_metres_north_image_frame_is_negative_y():
    """In an image-style frame (y down) with north up, up the plan (north) is -y."""
    frame = GeoFrame(HOME_LAT, HOME_LON, rotation=0, y_down=True)
    north = local_to_geo(frame, 0.0, -10.0)
    assert north == local_to_geo(GeoFrame(HOME_LAT, HOME_LON, y_down=False), 0.0, 10.0)
    south = local_to_geo(frame, 0.0, 10.0)
    assert south[0] == pytest.approx(HOME_LAT - 10 / 111131.75, abs=1e-7)
    # x is east either way when north is up.
    east = local_to_geo(frame, 10.0, 0.0)
    assert east[0] == HOME_LAT
    assert east[1] == pytest.approx(HOME_LON + 10 / 78847.0, abs=1e-7)


def test_rotation_90_points_plus_y_east():
    """rotation is the bearing of up on the plan; with y up, that is the bearing of +y."""
    frame = GeoFrame(HOME_LAT, HOME_LON, rotation=90, y_down=False)
    lat, lon = local_to_geo(frame, 0.0, 10.0)
    assert lat == pytest.approx(HOME_LAT, abs=1e-7)
    assert lon == pytest.approx(HOME_LON + 10 / 78847.0, abs=1e-7)
    # +x is 90 degrees clockwise from up: south.
    lat, lon = local_to_geo(frame, 10.0, 0.0)
    assert lat == pytest.approx(HOME_LAT - 10 / 111131.75, abs=1e-7)
    assert lon == pytest.approx(HOME_LON, abs=1e-7)


@pytest.mark.parametrize(
    ("rotation", "y_down", "x", "y", "east", "north"),
    [
        (0, False, 3, 4, 3, 4),
        (0, True, 3, 4, 3, -4),
        (90, False, 0, 5, 5, 0),
        (90, True, 0, -5, 5, 0),  # up the image is -y, and up faces east
        (180, False, 2, 0, -2, 0),
        (270, False, 0, 5, -5, 0),
        (45, False, 0, math.sqrt(2), 1, 1),
    ],
)
def test_east_north_conventions(rotation, y_down, x, y, east, north):
    frame = GeoFrame(0.0, 0.0, rotation=rotation, y_down=y_down)
    e, n = frame.to_east_north(x, y)
    assert e == pytest.approx(east, abs=1e-9)
    assert n == pytest.approx(north, abs=1e-9)


def test_scale_converts_units_to_metres():
    centimetres = GeoFrame(HOME_LAT, HOME_LON, scale=0.01)
    metres = GeoFrame(HOME_LAT, HOME_LON)
    assert local_to_geo(centimetres, 1000.0, 250.0) == local_to_geo(metres, 10.0, 2.5)


def test_origin_maps_to_anchor():
    assert local_to_geo(GeoFrame(-33.8688, 151.2093, rotation=33), 0.0, 0.0) == (-33.8688, 151.2093)


def test_output_is_rounded_to_1e7_degrees():
    lat, lon = local_to_geo(GeoFrame(HOME_LAT, HOME_LON, rotation=17.3), 3.21, -7.654)
    assert round(lat, geo.GEO_DECIMALS) == lat
    assert round(lon, geo.GEO_DECIMALS) == lon
    raw = local_to_geo(GeoFrame(HOME_LAT, HOME_LON, rotation=17.3), 3.21, -7.654, decimals=None)
    assert raw != (lat, lon)
    assert raw == pytest.approx((lat, lon), abs=5e-8)


def test_round_trip_seeded():
    rng = random.Random(761)
    for _ in range(300):
        frame = GeoFrame(
            latitude=rng.uniform(-70, 70),
            longitude=rng.uniform(-180, 180),
            rotation=rng.uniform(0, 360),
            y_down=rng.random() < 0.5,
            scale=rng.choice([1.0, 0.01, 0.3048]),
        )
        x = rng.uniform(-200, 200) / frame.scale
        y = rng.uniform(-200, 200) / frame.scale
        exact = geo_to_local(frame, *local_to_geo(frame, x, y, decimals=None))
        assert exact == pytest.approx((x, y), abs=1e-6 / frame.scale)
        rx, ry = geo_to_local(frame, *local_to_geo(frame, x, y))
        # 1e-7 degrees is at most about 1.1 cm in each axis.
        assert math.hypot(rx - x, ry - y) * frame.scale < 0.02


def test_longitude_wraps_at_the_antimeridian():
    frame = GeoFrame(0.0, 179.9999, y_down=False)
    lat, lon = local_to_geo(frame, 100.0, 0.0)  # 100 m east is about 0.0009 degrees
    assert -180 <= lon < -179.99
    assert geo_to_local(frame, lat, lon) == pytest.approx((100.0, 0.0), abs=0.02)


# --- validators and resolve_frame -------------------------------------------


@pytest.mark.parametrize("value", [None, True, "abc", float("nan"), float("inf"), 89.5, -90])
def test_invalid_latitudes(value):
    assert geo.valid_latitude(value) is None


def test_valid_values():
    assert geo.valid_latitude("-33.5") == -33.5
    assert geo.valid_longitude(-180) == -180.0
    assert geo.valid_longitude(180.5) is None
    assert geo.valid_rotation(-90) == 270.0
    assert geo.valid_rotation(720) == 0.0
    assert geo.valid_rotation(False) is None
    assert geo.valid_scale(0.01) == 0.01
    assert geo.valid_scale(0) is None
    assert geo.valid_scale(101) is None


def _resolve(**overrides):
    settings = {
        "latitude": None,
        "longitude": None,
        "rotation": None,
        "y_down": None,
        "scale": None,
        "home_latitude": HOME_LAT,
        "home_longitude": HOME_LON,
    } | overrides
    return resolve_frame(**settings)


def test_unset_anchor_uses_home_and_defaults():
    assert _resolve() == GeoFrame(HOME_LAT, HOME_LON, rotation=0.0, y_down=True, scale=1.0)


def test_saved_anchor_wins_over_home():
    frame = _resolve(latitude=-33.9, longitude=151.2, rotation=-90, y_down=False, scale=0.5)
    assert frame == GeoFrame(-33.9, 151.2, rotation=270.0, y_down=False, scale=0.5)


def test_half_or_invalid_anchor_falls_back_to_home():
    assert _resolve(latitude=10.0).latitude == HOME_LAT
    assert _resolve(latitude=95.0, longitude=10.0).longitude == HOME_LON


def test_invalid_rotation_and_scale_take_defaults():
    frame = _resolve(rotation="north", scale=-1)
    assert frame.rotation == geo.DEFAULT_ROTATION
    assert frame.scale == geo.DEFAULT_SCALE


def test_no_usable_anchor_gives_no_frame():
    assert _resolve(home_latitude=None, home_longitude=None) is None
