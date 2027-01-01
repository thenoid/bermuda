"""
Convert trilateration x/y (metres, in the home's own frame) to latitude/longitude.

Pure maths with no Home Assistant imports, so it is easy to test. Used by the
opt-in map tracker (device_tracker.BermudaGeoTracker) to put the trilateration
dot on HA's world map.

The frame (see :class:`GeoFrame`)
---------------------------------
Scanner positions are entered in metres from an origin corner, with x to the
right on the floorplan. ``y_down`` says which way y grows:

- ``y_down=True`` (the default, as the README recommends): y grows *down* the
  floorplan image, like screen coordinates.
- ``y_down=False``: y grows *up* the floorplan, like graph paper.

``rotation`` is the compass bearing, in degrees clockwise from true north, of
*up* on the floorplan (the top edge of the image). So a plan drawn with north
at the top has rotation 0 whichever way y grows, and one drawn with east at the
top has rotation 90. With ``y_down=False`` this is exactly the bearing of the
frame's +y axis. In both cases +x points 90 degrees clockwise from "up".

``scale`` multiplies the frame's units to get metres (1.0 when the positions
really are in metres).

Accuracy
--------
Offsets are turned into degrees on the local tangent plane (east/north/up) at
the origin, using the WGS84 meridional and prime-vertical radii of curvature
at the origin's latitude. The error of this flat approximation grows roughly
as d**2 * tan(latitude) / (2 * R) for an offset of d metres (R about 6371 km):
under 1 cm for offsets up to 200 m at latitudes up to 70 degrees, and about
1.4 mm at 100 m and 60 degrees. That is far below the metres of error in the
trilateration itself. Output is rounded to GEO_DECIMALS (1e-7 degrees, about
1.1 cm of latitude), so a round trip is good to about 2 cm.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

GEO_DECIMALS = 7
"""Decimal places of the published latitude/longitude (1e-7 degrees, about 1.1 cm)."""

# WGS84 ellipsoid.
WGS84_A = 6378137.0  # m, semi-major axis
WGS84_F = 1 / 298.257223563
WGS84_E2 = WGS84_F * (2 - WGS84_F)  # first eccentricity squared

# Frame defaults (const.py's DEFAULT_GEO_* options take these values).
DEFAULT_ROTATION = 0.0  # north is up on the plan
DEFAULT_Y_DOWN = True  # image-style frame, as the README recommends
DEFAULT_SCALE = 1.0  # positions are in metres

# Validation limits, shared with the options flow.
GEO_MAX_ABS_LATITUDE = 89.0  # the tangent plane degenerates at the poles
GEO_MIN_SCALE = 0.01
GEO_MAX_SCALE = 100.0


def metres_per_degree(latitude: float) -> tuple[float, float]:
    """Return (metres per degree of latitude, metres per degree of longitude) at ``latitude`` (WGS84)."""
    phi = math.radians(latitude)
    w = 1 - WGS84_E2 * math.sin(phi) ** 2
    meridional = WGS84_A * (1 - WGS84_E2) / w**1.5  # M, north-south radius of curvature
    prime_vertical = WGS84_A / math.sqrt(w)  # N, east-west radius of curvature
    return math.radians(meridional), math.radians(prime_vertical * math.cos(phi))


def _wrap_longitude(longitude: float) -> float:
    """Wrap a longitude into [-180, 180)."""
    return (longitude + 180.0) % 360.0 - 180.0


@dataclass(frozen=True, slots=True)
class GeoFrame:
    """Where the home's x/y frame sits on the globe. See the module docstring for the conventions."""

    latitude: float  # of the frame's (0, 0)
    longitude: float
    rotation: float = DEFAULT_ROTATION  # bearing of "up" on the plan, degrees clockwise from true north
    y_down: bool = DEFAULT_Y_DOWN
    scale: float = DEFAULT_SCALE  # metres per frame unit

    def to_east_north(self, x: float, y: float) -> tuple[float, float]:
        """Return the (east, north) offset in metres of frame point (x, y) from the origin."""
        up = -y if self.y_down else y
        rot = math.radians(self.rotation)
        cos_r, sin_r = math.cos(rot), math.sin(rot)
        east = self.scale * (x * cos_r + up * sin_r)
        north = self.scale * (-x * sin_r + up * cos_r)
        return east, north

    def from_east_north(self, east: float, north: float) -> tuple[float, float]:
        """Inverse of :meth:`to_east_north`."""
        rot = math.radians(self.rotation)
        cos_r, sin_r = math.cos(rot), math.sin(rot)
        x = (east * cos_r - north * sin_r) / self.scale
        up = (east * sin_r + north * cos_r) / self.scale
        return x, (-up if self.y_down else up)


def local_to_geo(frame: GeoFrame, x: float, y: float, decimals: int | None = GEO_DECIMALS) -> tuple[float, float]:
    """
    Return (latitude, longitude) in degrees of frame point (x, y).

    Rounded to ``decimals`` places (None for no rounding).
    """
    east, north = frame.to_east_north(x, y)
    per_deg_lat, per_deg_lon = metres_per_degree(frame.latitude)
    latitude = frame.latitude + north / per_deg_lat
    longitude = _wrap_longitude(frame.longitude + east / per_deg_lon)
    if decimals is not None:
        latitude = round(latitude, decimals)
        longitude = round(longitude, decimals)
    return latitude, longitude


def geo_to_local(frame: GeoFrame, latitude: float, longitude: float) -> tuple[float, float]:
    """Inverse of :func:`local_to_geo` (without rounding): (x, y) in frame units."""
    per_deg_lat, per_deg_lon = metres_per_degree(frame.latitude)
    north = (latitude - frame.latitude) * per_deg_lat
    east = _wrap_longitude(longitude - frame.longitude) * per_deg_lon
    return frame.from_east_north(east, north)


def _finite(value: Any) -> float | None:
    """``value`` as a finite float, or None (booleans are not numbers here)."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def valid_latitude(value: Any) -> float | None:
    """A usable anchor latitude, or None."""
    number = _finite(value)
    return number if number is not None and abs(number) <= GEO_MAX_ABS_LATITUDE else None


def valid_longitude(value: Any) -> float | None:
    """A usable anchor longitude, or None."""
    number = _finite(value)
    return number if number is not None and -180.0 <= number <= 180.0 else None


def valid_rotation(value: Any) -> float | None:
    """A rotation in degrees (any finite number), normalised to [0, 360), or None."""
    number = _finite(value)
    return None if number is None else number % 360.0


def valid_scale(value: Any) -> float | None:
    """A usable scale, or None."""
    number = _finite(value)
    return number if number is not None and GEO_MIN_SCALE <= number <= GEO_MAX_SCALE else None


def resolve_frame(
    *,
    latitude: Any,
    longitude: Any,
    rotation: Any,
    y_down: Any,
    scale: Any,
    home_latitude: Any,
    home_longitude: Any,
) -> GeoFrame | None:
    """
    Build the frame from the saved settings, falling back where they are unset or invalid.

    The anchor is the saved ``latitude``/``longitude`` pair if both are valid,
    otherwise HA's home location (``home_latitude``/``home_longitude``), so an
    unset anchor follows HA's home. Returns None if neither gives a usable
    anchor. An unset or invalid rotation, y_down or scale takes its default.
    """
    lat, lon = valid_latitude(latitude), valid_longitude(longitude)
    if lat is None or lon is None:
        lat, lon = valid_latitude(home_latitude), valid_longitude(home_longitude)
    if lat is None or lon is None:
        return None
    rot = valid_rotation(rotation)
    metres = valid_scale(scale)
    return GeoFrame(
        latitude=lat,
        longitude=lon,
        rotation=DEFAULT_ROTATION if rot is None else rot,
        y_down=DEFAULT_Y_DOWN if y_down is None else bool(y_down),
        scale=DEFAULT_SCALE if metres is None else metres,
    )
