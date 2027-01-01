"""
Area (and therefore Floor) selection for Bermuda devices.

This is the "closest scanner" race that decides which scanner's Area a device is
in. It was moved here out of ``coordinator.py`` with no change in behaviour; the
coordinator keeps ``_refresh_areas_by_min_distance`` / ``_refresh_area_by_min_distance``
as thin wrappers, and ``BermudaDataUpdateCoordinator.AreaTests`` still refers to
the ``AreaTests`` class defined here.

How a device's area is chosen (``refresh_area_by_min_distance``)
-----------------------------------------------------------------

1. The device's current ``area_advert`` is the *incumbent* (it may be None).
2. The candidate adverts are ``device.adverts.values()``, in dict order.
3. **Candidate policy (the seam, see below).** If ``candidate_policy_for(options)``
   returns a policy, it may narrow the candidates and/or replace the incumbent
   before the race runs. Today it always returns None, so this step is a no-op.
4. ``run_area_race`` walks the candidates. Each step is a two-way race between
   the current leader and one challenger:

   - a challenger must pass ``is_area_candidate`` (advert not older than
     ``AREA_MAX_AD_AGE``, has an ``rssi_distance`` within its scanner's
     ``max_radius`` or the global ``CONF_MAX_RADIUS``, and has an area);
   - an invalid leader (None, or no distance / area) loses instantly;
   - a challenger that is farther can not win;
   - same area and more than 1 s newer (and not farther) wins;
   - the historical min/max test (hysteresis) can award a win above 15%
     difference; otherwise anything under 30% difference loses;
   - anything left wins ("WIN by not losing!").

   Note that the incumbent itself is never re-validated, and that the result can
   depend on the order of the candidates. Both are existing behaviour and are
   pinned by ``tests/test_area_selection.py``.
5. If the winner changed and a test produced a reason, ``AreaTests.sensortext()``
   is stored in ``device.diag_area_switch``.
6. ``device.apply_scanner_selection(winner)`` sets area_advert, area, floor,
   distance and rssi from the winning advert (or clears them for None). The floor
   is always the winning advert's area's floor.

The floor-vote seam (for wave 2)
--------------------------------

Today the floor is a by-product of the single winning scanner. The planned
*floor vote* (TRILATERATION_PLAN.md, section 0, decision 4) instead picks the
floor first, from how well each floor's *group* of scanners hears the device,
and then runs the existing race only among scanners on that floor.

That policy plugs in at step 3 as a ``CandidatePolicy``::

    def floor_vote_policy(device, incumbent, candidates, max_radius, nowstamp):
        eligible = [a for a in candidates if is_area_candidate(a, max_radius, nowstamp)]
        floor_id = ...  # vote using the eligible adverts, grouped by floor
        on_floor = [a for a in candidates if <advert's floor> == floor_id]
        if incumbent is not None and <incumbent's floor> != floor_id:
            incumbent = None  # a leader on another floor must not defend its area
        return incumbent, on_floor

and is enabled by a (default off) option in ``candidate_policy_for``::

    def candidate_policy_for(options):
        if options.get(CONF_FLOOR_VOTE):
            return floor_vote_policy
        return None

Remember that new options must also be added to the coordinator's options
defaults and whitelist. With no policy selected, behaviour is exactly the race
described above.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from bluetooth_data_tools import monotonic_time_coarse

from .const import (
    _LOGGER,
    AREA_MAX_AD_AGE,
    CONF_MAX_RADIUS,
    DEFAULT_MAX_RADIUS,
)

if TYPE_CHECKING:
    from .bermuda_advert import BermudaAdvert
    from .bermuda_device import BermudaDevice

CandidatePolicy = Callable[
    ["BermudaDevice", "BermudaAdvert | None", Iterable["BermudaAdvert"], float, float],
    tuple["BermudaAdvert | None", Iterable["BermudaAdvert"]],
]
"""
Hook run before the area race: ``(device, incumbent, candidates, max_radius, nowstamp)``.

Returns ``(incumbent, candidates)`` to race with. See the module docstring.
"""


@dataclass
class AreaTests:
    """
    Holds the results of Area-based tests.

    Likely to become a stand-alone class for performing the whole area-selection
    process.
    """

    device: str = ""
    scannername: tuple[str, str] = ("", "")
    areas: tuple[str, str] = ("", "")
    pcnt_diff: float = 0  # distance percentage difference.
    same_area: bool = False  # The old scanner is in the same area as us.
    # last_detection: tuple[float, float] = (0, 0)  # bt manager's last_detection field. Compare with ours.
    last_ad_age: tuple[float, float] = (0, 0)  # seconds since we last got *any* ad from scanner
    this_ad_age: tuple[float, float] = (0, 0)  # how old the *current* advert is on this scanner
    distance: tuple[float, float] = (0, 0)
    hist_min_max: tuple[float, float] = (0, 0)  # min/max distance from history
    # velocity: tuple[float, float] = (0, 0)
    # last_closer: tuple[float, float] = (0, 0)  # since old was closer and how long new has been closer
    reason: str | None = None  # reason/result

    def sensortext(self) -> str:
        """Return a text summary suitable for use in a sensor entity."""
        out = ""
        for var, val in vars(self).items():
            out += f"{var}|"
            if isinstance(val, tuple):
                for v in val:
                    if isinstance(v, float):
                        out += f"{v:.2f}|"
                    else:
                        out += f"{v}"
                # out += "\n"
            elif var == "pcnt_diff":
                out += f"{val:.3f}"
            else:
                out += f"{val}"
            out += "\n"
        return out[:255]

    def __str__(self) -> str:
        """
        Create string representation for easy debug logging/dumping
        and potentially a sensor for logging Area decisions.
        """
        out = ""
        for var, val in vars(self).items():
            out += f"** {var:20} "
            if isinstance(val, tuple):
                for v in val:
                    if isinstance(v, float):
                        out += f"{v:.2f} "
                    else:
                        out += f"{v} "
                out += "\n"
            elif var == "pcnt_diff":
                out += f"{val:.3f}\n"
            else:
                out += f"{val}\n"
        return out


def candidate_policy_for(options: Mapping[str, Any]) -> CandidatePolicy | None:
    """
    Return the candidate policy to run before the area race, or None for none.

    This is the switch for alternative selection strategies such as the floor
    vote (see the module docstring). No policy exists yet, so this always
    returns None and the race sees every advert, exactly as before.
    """
    return None


def refresh_areas_by_min_distance(
    devices: Iterable[BermudaDevice],
    refresh_one: Callable[[BermudaDevice], None],
) -> None:
    """Set area for ALL devices based on closest beacon."""
    for device in devices:
        if (
            # device.is_scanner is not True  # exclude scanners.
            device.create_sensor  # include any devices we are tracking
            # or device.metadevice_type in METADEVICE_SOURCETYPES  # and any source devices for PBLE, ibeacon etc
        ):
            refresh_one(device)


def refresh_area_by_min_distance(
    device: BermudaDevice,
    options: Mapping[str, Any],
    nowstamp: float | None = None,
) -> None:
    """Very basic Area setting by finding closest proxy to a given device."""
    # The current area_scanner (which might be None) is the one to beat.
    incumbent: BermudaAdvert | None = device.area_advert
    candidates: Iterable[BermudaAdvert] = device.adverts.values()

    _max_radius = options.get(CONF_MAX_RADIUS, DEFAULT_MAX_RADIUS)
    if nowstamp is None:
        nowstamp = monotonic_time_coarse()

    # Seam for alternative strategies (eg the floor vote). None means "plain race".
    policy = candidate_policy_for(options)
    if policy is not None:
        incumbent, candidates = policy(device, incumbent, candidates, _max_radius, nowstamp)

    incumbent, tests = run_area_race(device, incumbent, candidates, _max_radius, nowstamp)

    if device.area_advert != incumbent and tests.reason is not None:
        device.diag_area_switch = tests.sensortext()

    # Apply the newly-found closest scanner (or apply None if we didn't find one)
    device.apply_scanner_selection(incumbent)


def is_area_candidate(challenger: BermudaAdvert, max_radius: float, nowstamp: float) -> bool:
    """
    Return True if this advert is allowed to contend for the device's area.

    This only judges the advert itself, not how it compares to the incumbent.
    """
    # No winning with stale adverts. If we didn't win back when it was fresh,
    # we've no business winning now. This guards against a single advert
    # being reported by two proxies at slightly different times, and the area
    # switching to the later one after the reading times out on the first.
    # The timeout value is fairly arbitrary, if it's too small then we risk
    # ignoring valid reports from slow proxies (or if our processing loop is
    # delayed / lengthened). Too long and we add needless jumping around for a
    # device that isn't actually being actively detected.
    if challenger.stamp < nowstamp - AREA_MAX_AD_AGE:
        # our ad is too old.
        return False

    # If we are too far away or don't have an area, we cannot win...
    # A scanner may define its own tighter max_radius (per-scanner override
    # of the global CONF_MAX_RADIUS; 0 = use global) so that an over-reading
    # proxy cannot claim a device that is really beyond its useful range.
    challenger_max_radius = challenger.scanner_device.max_radius or max_radius
    return not (
        challenger.rssi_distance is None
        or challenger.rssi_distance > challenger_max_radius
        or challenger.area_id is None
    )


def run_area_race(
    device: BermudaDevice,
    incumbent: BermudaAdvert | None,
    candidates: Iterable[BermudaAdvert],
    max_radius: float,
    nowstamp: float,
) -> tuple[BermudaAdvert | None, AreaTests]:
    """
    Race the candidates against the incumbent, and return the winner and the last tests.

    Has no side effects on the device; the caller records diagnostics and applies
    the winner.
    """
    tests = AreaTests()
    tests.device = device.name

    _superchatty = False  # Set to true for very verbose logging about area wins
    # if device.name in ("Ash Pixel IRK", "Garage", "Melinda iPhone"):
    #     _superchatty = True

    for challenger in candidates:
        # Check each scanner and any time one is found to be closer / better than
        # the existing closest_scanner, replace it. At the end we should have the
        # right one. In theory.
        #
        # Note that rssi_distance is smoothed/filtered, and might be None if the last
        # reading was old enough that our algo decides it's "away".
        #
        # Every loop, every test is just a two-way race.

        # Is the challenger an invalid contender?
        if (
            # no competing against ourselves...
            incumbent is challenger  # no competing against ourselves.
        ):
            continue

        # Stale, too far away, or without an area: it cannot win.
        if not is_area_candidate(challenger, max_radius, nowstamp):
            continue

        # At this point the challenger is a vaild contender...

        # Is the incumbent a valid contender?

        # If closest scanner lacks critical data, we win.
        if (
            incumbent is None or incumbent.rssi_distance is None or incumbent.area_id is None
            # Extra checks that are redundant but make linting easier later...
            # or closest_advert.hist_distance_by_interval is None
        ):
            # Default Instawin!
            incumbent = challenger
            if _superchatty:
                _LOGGER.debug(
                    "%s IS closesr to %s: Encumbant is invalid",
                    device.name,
                    challenger.name,
                )
            continue

        # NOTE:
        # From here on in, don't award a win directly. Instead award a loss if the new scanner is
        # not a contender, but otherwise build a set of test scores and make a determination at the
        # end.

        # If we ARE NOT ACTUALLY CLOSER(!) we can not win.
        if incumbent.rssi_distance < challenger.rssi_distance:
            # we are not even closer!
            continue

        tests.reason = None  # ensure we don't trigger logging if no decision was made.
        tests.same_area = incumbent.area_id == challenger.area_id
        tests.areas = (incumbent.area_name or "", challenger.area_name or "")
        tests.scannername = (incumbent.name, challenger.name)
        tests.distance = (incumbent.rssi_distance, challenger.rssi_distance)
        # tests.velocity = (
        #     next((val for val in closest_scanner.hist_velocity), 0),
        #     next((val for val in scanner.hist_velocity), 0),
        # )

        # How recently have we heard from the scanners themselves (not just for this device's adverts)?
        tests.last_ad_age = (
            nowstamp - incumbent.scanner_device.last_seen,
            nowstamp - challenger.scanner_device.last_seen,
        )

        # How old are the ads?
        tests.this_ad_age = (
            nowstamp - incumbent.stamp,
            nowstamp - challenger.stamp,
        )

        # Calculate the percentage difference between the challenger and incumbent's distances
        _pda = challenger.rssi_distance
        _pdb = incumbent.rssi_distance
        tests.pcnt_diff = abs(_pda - _pdb) / ((_pda + _pdb) / 2)

        # Same area. Confirm freshness and distance.
        if (
            tests.same_area
            and (tests.this_ad_age[0] > tests.this_ad_age[1] + 1)
            and tests.distance[0] >= tests.distance[1]
        ):
            tests.reason = "WIN awarded for same area, newer, closer advert"
            incumbent = challenger
            continue

        # Hysteresis.
        # If our worst reading in max_seconds is still closer than the incumbent's **best** reading
        # in that time, and we are over a PD threshold, we win.
        #
        min_history = 3  # we must have at least this much history
        history_window = 5  # the time period to compare between us and incumbent
        pdiff_outright = 0.30  # Percentage difference to win outright / instantly
        pdiff_historical = 0.15  # Percentage difference required to win on historical test
        if len(challenger.hist_distance_by_interval) > min_history:  # we have enough history, let's go..
            tests.hist_min_max = (
                min(incumbent.hist_distance_by_interval[:history_window]),  # The closest that the incumbent has been
                max(
                    challenger.hist_distance_by_interval[:history_window]
                ),  # The **furthest** we have been in that time
            )
            if (
                tests.hist_min_max[1] < tests.hist_min_max[0]
                and tests.pcnt_diff > pdiff_historical  # and we're significantly closer.
            ):
                tests.reason = "WIN on historical min/max"
                incumbent = challenger
                continue

        if tests.pcnt_diff < pdiff_outright:
            # Didn't make the cut. We're not "different enough" given how
            # recently the previous nearest was updated.
            tests.reason = "LOSS - failed on percentage_difference"
            continue

        # If we made it through all of that, we're winning, so far!
        tests.reason = "WIN by not losing!"

        incumbent = challenger

    if _superchatty and tests.reason is not None:
        _LOGGER.info(
            "***************\n**************** %s *******************\n%s",
            tests.reason,
            tests,
        )

    return incumbent, tests
