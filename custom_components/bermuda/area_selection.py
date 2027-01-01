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
   before the race runs. With the default options it returns None, so this step
   is a no-op.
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

The floor vote (``CONF_FLOOR_VOTE``, default off)
-------------------------------------------------

Without it the floor is a by-product of the single winning scanner, so one
scanner straight through the floor (the Basement Theater's proxy 3 m below the
First Floor Living Room) can beat the three Living Room proxies 4-6 m away
across the room. The floor vote (TRILATERATION_PLAN.md, section 0, decision 4)
picks the floor first, from how well each floor's *group* of scanners hears the
device, and then runs the unchanged race among that floor's scanners only.
``candidate_policy_for`` returns ``floor_vote_policy`` when the option is on.

*Groups.* A scanner's group is the floor of its area (``scanner_device.floor_id``).
Scanners whose area has no floor form one extra group, ``NO_FLOOR`` (shown as
"No floor"), so a home that puts only some areas on floors still works. If no
advert of the device comes from a scanner on a floor (in particular, a home with
no floors at all, ``have_floors`` False), the policy changes nothing and the race
runs exactly as without the option.

*Scores* (``score_floors``, one pass over the adverts, so O(adverts)):

- Only adverts that pass ``is_area_candidate`` (the same freshness, max_radius and
  has-an-area filters as the race) are *heard*. A metadevice or a rotating MAC can
  have several adverts per scanner; each scanner counts once, with its nearest
  heard distance.
- ``known`` for a floor is how many scanners it has: the coordinator's
  ``floor_roster`` (``count_scanners_by_floor``, computed once per update cycle
  from every scanner with an area that reported anything in the last
  ``FLOOR_VOTE_ROSTER_MAX_AGE`` (60) seconds, so an offline proxy does not count),
  and never fewer than the floor's scanners with an advert (with an area, fresh
  or not) for this device. Without a roster (direct calls, tests) only the
  latter are counted. Counting from the adverts alone would let a 7-proxy
  Basement heard only by its 2 Theater proxies pose as a 2-proxy floor.
- Each floor with at least one heard scanner is scored from its best
  ``k = min(FLOOR_VOTE_TOP_K, known)`` distances, as a weighted mean with rank
  weights ``FLOOR_VOTE_WEIGHTS`` (nearest weighs most). Lower is better. Floors
  with nothing heard are not candidates.
- If fewer than ``k`` of the floor's scanners are heard, each missing slot is
  filled with ``FLOOR_VOTE_MISSING_FACTOR`` times the floor's nearest distance,
  capped at the global max_radius (and never nearer than the floor's farthest
  heard scanner). A floor whose scanners *could* hear the device but mostly do not
  is weaker evidence than one where several do.

*Comparing floors of different sizes.* Two floors are always compared on the
same number of ranks: as many as the floor with fewer ranks has
(``score_ratio``: ``k = min(len(a.ranks), len(b.ranks))``, each floor's
``score_on(k)``). A floor's own ``score`` uses all its ``min(3, known)``
ranks, and the 2nd and 3rd nearest of a big floor can only be farther than its
nearest, so comparing a 3-rank score with a 2- or 1-rank one would favour small
floors for being small: the 2-proxy Garages at 2.0 and 3.0 m (2.40) beat a
First Floor heard at 1.5, 4 and 6 m (3.08) although the nearest proxy is on the
First Floor. On 2 ranks that is 2.40 vs 2.50, inside the margin below.

So a small floor is not penalised for scanners it does not have (the Garages
are compared on 2 distances, a one-scanner shed on 1), and not favoured either.
Big floors are not favoured for being big: at most their best 3 count. A floor
is only penalised for scanners it has that are *not* hearing the device, which
is exactly the one-theater-proxy-through-the-floor case (a 7-proxy Basement
heard by one proxy is padded on ranks 2 and 3, which a 3+ proxy floor compares
it on). Weighting the nearest scanner most keeps sparse groups (Outside: 6
proxies around the house, a device in the yard is usually near only one or two)
competitive with dense indoor floors.

Floor A *beats* floor B when A scores more than ``FLOOR_VOTE_MARGIN`` (10%)
below B on their common ranks (``beats``). Because the number of ranks depends
on the pair, the scores are not one ladder and "beats" is not transitive: a
1-scanner Shed can beat a 12-scanner First Floor on 1 rank, the 2-scanner
Garages beat the Shed on 1 rank, and the First Floor beat the Garages on 2
ranks. Moving to whichever floor beats the current one would then go round
that circle for ever on constant readings. So the vote compares each floor
with one *reference* floor (``choose_floor``) and only moves to a floor that
beats the reference *and is itself beaten by no floor* (``is_unbeaten``); of
several, the *best* is the one that beats the reference by the largest factor
(``best_challenger``). When no floor qualifies, the reference stays, and in a
circle like the one above nothing qualifies, so the current floor is kept.
This cannot cycle: after a move to floor X, leaving X needs a floor that beats
X, and there was none. With constant readings the floor changes at most once.

The reference is the current floor, or, without one, the floor of the nearest
heard scanner, which is what the plain race would follow. Starting from there
and asking the group evidence to overturn it by a clear margin means the vote
only departs from the plain race when several scanners agree, as in the
theater case (First Floor 4.67 vs Basement 5.42, on 3 ranks: 14% better).

*Hysteresis* (``FLOOR_VOTE_MARGIN``, ``FLOOR_VOTE_CYCLES``). The *current* floor
is the incumbent advert's floor. It is *beaten* in a refresh when there is a
best floor to move to as above, or when nothing on it is heard at all (then the
best floor is found from the nearest floor as reference, and is the nearest
floor itself if no unbeaten floor beats it). After ``FLOOR_VOTE_CYCLES`` (3)
consecutive beaten refreshes (about 3 s at the usual 1.05 s update interval) the
floor changes to that refresh's best floor. The streak counts beatings by *any*
floor, so two floors taking turns at being best (the Garages and Outside at the
garage door) still unseat a floor they both clearly beat. A refresh that is not
beaten resets the streak, so a device on the stairs whose scores wobble around
each other stays put. While the current floor is held but nothing on it is
heard, the race only sees that floor's (stale) adverts, so it keeps the
incumbent, as the plain race would. The best floor is taken at once only when
there is no current floor (no incumbent, or one the race would not defend
either: no distance or no area). The latest challenger and the streak live on
the device (``floor_vote_challenger``, ``floor_vote_streak``).

*The race within the floor.* Candidates are cut down to the chosen floor's
adverts. An incumbent on another floor is dropped (passed to the race as None),
so it can not defend its area; an incumbent on the chosen floor keeps all its
usual advantages (percentage and historical hysteresis).

*Diagnostics.* Every refresh stores the vote (a ``FloorVote``) in
``device.diag_floor_vote``. Its summary text is built only when it is read
(``dump_devices`` shows it as text, and a recorded switch uses it), not on every
refresh of every device. The summary reads eg
``First Floor* 4.67 (3/12), Basement 5.33 (3/7); challenger Basement 1/3``:
the chosen floor (marked ``*``; a held current floor with nothing heard shows
as ``Name* -``) and then the others in the order they compare with it (lowest
``score_ratio`` first), each with heard/known scanners, then any challenger's
streak. A floor compared with the chosen one on fewer ranks than either has
also shows both compared scores, eg ``Garages 2.40 (2/2) [top 2: 2.40 vs
2.50]``. When a switch is recorded, the full summary is also kept in
``device.diag_area_switch_floors``, which the Area Switch Diagnostic sensor
shows as its ``floor_vote`` attribute (it only changes on a switch, so it adds no
recorder churn). The sensor's text itself ends with a ``floors|`` line holding
only ``FLOOR_VOTE_DIAG_FLOORS`` (2) floors: the chosen one and its closest rival; it is
the first thing cut by the 255 character limit, so with long names it may not
fit, but the ``reason`` line gets priority. When the floor vote
unseats an incumbent on another floor, the race itself never compared the two
(the old incumbent was not in it), so the diag text is rebuilt for *old
incumbent vs winner* with the reason ``FLOOR_VOTE_REASON``; the usual text
would have described an unrelated race between two scanners on the new floor.

Adding another policy
---------------------

A ``CandidatePolicy`` takes ``(device, incumbent, candidates, max_radius, nowstamp)``
and returns ``(incumbent, candidates)`` to race with (``floor_vote_policy`` also
takes the keyword-only ``floor_roster``, which ``refresh_area_by_min_distance``
passes through to it alone). Select it in
``candidate_policy_for``, and remember that new options must also be added to
the coordinator's options defaults and whitelist. With no policy selected,
behaviour is exactly the race described above.
"""

from __future__ import annotations

import heapq
import math
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from bluetooth_data_tools import monotonic_time_coarse

from .const import (
    _LOGGER,
    AREA_MAX_AD_AGE,
    CONF_FLOOR_VOTE,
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

# Floor vote constants. See "The floor vote" in the module docstring.
FLOOR_VOTE_TOP_K = 3
"""At most this many of a floor's nearest heard scanners make up its score."""
FLOOR_VOTE_WEIGHTS = (3.0, 2.0, 1.0)
"""Rank weights for those distances, nearest first. Must have FLOOR_VOTE_TOP_K entries."""
FLOOR_VOTE_MISSING_FACTOR = 3.0
"""A known scanner that is not heard counts as this many times the floor's nearest distance."""
FLOOR_VOTE_MARGIN = 0.10
"""A challenger floor's score must be this fraction below the current floor's score..."""
FLOOR_VOTE_CYCLES = 3
"""...in this many consecutive refreshes before the floor changes."""
FLOOR_VOTE_ROSTER_MAX_AGE = 60.0
"""A scanner silent for longer than this (seconds) is left out of its floor's roster."""
FLOOR_VOTE_DIAG_FLOORS = 2
"""How many floors the ``floors|`` line of the diag text shows: the chosen one, then its closest rivals."""
FLOOR_VOTE_REASON = "WIN on floor vote"
"""AreaTests reason recorded when the floor vote unseats an incumbent on another floor."""
NO_FLOOR = "<no floor>"
"""Group key for scanners whose area has no floor. Not a possible HA floor_id (those are slugs)."""
NO_FLOOR_NAME = "No floor"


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
    # Floor-vote summary (only set while CONF_FLOOR_VOTE is on). Kept last, and left
    # out of the text entirely when empty, so the text is unchanged with the option off
    # and the 255 character limit cuts this before the reason.
    floors: str = ""

    def sensortext(self) -> str:
        """Return a text summary suitable for use in a sensor entity."""
        out = ""
        for var, val in vars(self).items():
            if var == "floors" and not val:
                continue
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
            if var == "floors" and not val:
                continue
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

    This is the switch for alternative selection strategies. ``CONF_FLOOR_VOTE``
    selects ``floor_vote_policy``; with it off (the default) this returns None and
    the race sees every advert, exactly as before.
    """
    if options.get(CONF_FLOOR_VOTE):
        return floor_vote_policy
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
    floor_roster: Mapping[str, int] | None = None,
) -> None:
    """
    Very basic Area setting by finding closest proxy to a given device.

    ``floor_roster`` (from ``count_scanners_by_floor``, once per cycle) is only
    used by the floor vote; None makes it count scanners from the device's adverts.
    """
    # The current area_scanner (which might be None) is the one to beat.
    incumbent: BermudaAdvert | None = device.area_advert
    candidates: Iterable[BermudaAdvert] = device.adverts.values()

    _max_radius = options.get(CONF_MAX_RADIUS, DEFAULT_MAX_RADIUS)
    if nowstamp is None:
        nowstamp = monotonic_time_coarse()

    # Seam for alternative strategies (eg the floor vote). None means "plain race".
    policy = candidate_policy_for(options)
    if policy is floor_vote_policy:
        incumbent, candidates = floor_vote_policy(
            device, incumbent, candidates, _max_radius, nowstamp, floor_roster=floor_roster
        )
    elif policy is not None:
        incumbent, candidates = policy(device, incumbent, candidates, _max_radius, nowstamp)
    # Set when the floor vote dropped an incumbent on another floor: that incumbent
    # is not in the race, so the race's own tests can not explain the switch.
    unseated = device.area_advert if policy is floor_vote_policy and incumbent is None else None

    incumbent, tests = run_area_race(device, incumbent, candidates, _max_radius, nowstamp)

    if policy is floor_vote_policy and unseated is not None and incumbent is not None and incumbent is not unseated:
        tests = floor_switch_tests(device, unseated, incumbent, nowstamp)

    if device.area_advert != incumbent and tests.reason is not None:
        if policy is floor_vote_policy:
            # The vote's text is only built here, on a recorded switch.
            vote: FloorVote | None = getattr(device, "diag_floor_vote", None)
            tests.floors = vote.summary(limit=FLOOR_VOTE_DIAG_FLOORS) if vote is not None else ""
            # The full summary, untruncated, for the diagnostic sensor's attribute.
            device.diag_area_switch_floors = str(vote) if vote is not None else None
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


# ---------------------------------------------------------------------------
# The floor vote (CONF_FLOOR_VOTE). See the module docstring.
# ---------------------------------------------------------------------------


@dataclass
class FloorScore:
    """One floor's standing in the floor vote. Lower ``score`` is better."""

    key: str  # floor_id, or NO_FLOOR
    name: str
    score: float  # the weighted mean of all of ``ranks``
    heard: int  # scanners on this floor with an advert that passes is_area_candidate
    known: int  # scanners on this floor: the roster's count, or at least those with an advert for the device
    # The distances the score is made of, nearest first: min(FLOOR_VOTE_TOP_K, known)
    # of them, unheard slots padded. Empty means ``score`` is all there is.
    ranks: tuple[float, ...] = ()

    @property
    def nearest(self) -> float:
        """The floor's nearest heard distance."""
        return self.ranks[0] if self.ranks else self.score

    def score_on(self, k: int) -> float:
        """The score from the floor's nearest ``k`` ranks only (``score`` itself for all of them)."""
        if k >= len(self.ranks):
            return self.score
        return _rank_score(self.ranks[:k])


def _rank_score(ranks: tuple[float, ...] | list[float]) -> float:
    weights = FLOOR_VOTE_WEIGHTS[: len(ranks)]
    return sum(w * d for w, d in zip(weights, ranks, strict=True)) / sum(weights)


def compared_on(a: FloorScore, b: FloorScore) -> int:
    """How many ranks two floors are compared on: as many as the one with fewer has (0 for no ranks)."""
    return min(len(a.ranks), len(b.ranks))


def score_ratio(challenger: FloorScore, reference: FloorScore) -> float:
    """
    ``challenger``'s score over ``reference``'s, both on the ranks both have. Below 1 is better.

    Floors without ranks (built by hand) compare their plain scores.
    """
    k = compared_on(challenger, reference)
    ours = challenger.score_on(k) if k else challenger.score
    theirs = reference.score_on(k) if k else reference.score
    if theirs <= 0:
        return 1.0 if ours <= 0 else math.inf
    return ours / theirs


def floor_key(advert: BermudaAdvert) -> str:
    """Return the floor-vote group of an advert's scanner: its floor_id, or NO_FLOOR."""
    floor_id = getattr(advert.scanner_device, "floor_id", None)
    return NO_FLOOR if floor_id is None else floor_id


def count_scanners_by_floor(scanners: Iterable[Any], nowstamp: float) -> dict[str, int]:
    """
    Count the scanners in each floor-vote group, for ``score_floors``' roster.

    Only scanners with an area (the others can never win an area) that have
    reported anything within ``FLOOR_VOTE_ROSTER_MAX_AGE`` count, so a proxy that
    is offline does not hold its floor back. Call once per update cycle; O(scanners).
    """
    roster: dict[str, int] = {}
    for scanner in scanners:
        if getattr(scanner, "area_id", None) is None:
            continue
        if getattr(scanner, "last_seen", 0) < nowstamp - FLOOR_VOTE_ROSTER_MAX_AGE:
            continue
        floor_id = getattr(scanner, "floor_id", None)
        key = NO_FLOOR if floor_id is None else floor_id
        roster[key] = roster.get(key, 0) + 1
    return roster


def score_floors(
    candidates: Iterable[BermudaAdvert],
    max_radius: float,
    nowstamp: float,
    floor_roster: Mapping[str, int] | None = None,
) -> tuple[dict[str, FloorScore], bool]:
    """
    Score each floor from the device's adverts, in one pass.

    Returns ``(scores, any_floor)``: a FloorScore for every floor with at least one
    heard scanner, and whether any advert (with an area) came from a scanner on a
    real floor. With ``any_floor`` False there is nothing to vote on.

    ``floor_roster`` maps floor keys to how many scanners each floor has (see
    ``count_scanners_by_floor``). Without it, only scanners with an advert for
    this device are counted, which under-counts a floor whose other scanners
    have never heard the device.
    """
    nearest: dict[int, float] = {}  # id(scanner_device) -> nearest heard distance
    scanner_floor: dict[int, str] = {}  # id(scanner_device) -> floor key, for every scanner with an advert
    floor_names: dict[str, str] = {}
    any_floor = False
    for advert in candidates:
        if advert.area_id is None:
            continue
        scanner = advert.scanner_device
        sid = id(scanner)
        if sid not in scanner_floor:
            key = floor_key(advert)
            scanner_floor[sid] = key
            if key not in floor_names:
                if key == NO_FLOOR:
                    floor_names[key] = NO_FLOOR_NAME
                else:
                    any_floor = True
                    floor_names[key] = getattr(scanner, "floor_name", None) or key
        if is_area_candidate(advert, max_radius, nowstamp):
            distance = advert.rssi_distance
            if sid not in nearest or distance < nearest[sid]:
                nearest[sid] = distance

    known: dict[str, int] = {}
    heard: dict[str, list[float]] = {}
    for sid, key in scanner_floor.items():
        known[key] = known.get(key, 0) + 1
        if sid in nearest:
            heard.setdefault(key, []).append(nearest[sid])
    if floor_roster:
        for key, count in known.items():
            known[key] = max(count, floor_roster.get(key, 0))

    scores: dict[str, FloorScore] = {}
    for key, distances in heard.items():
        k = min(FLOOR_VOTE_TOP_K, known[key])
        best = heapq.nsmallest(k, distances)
        if len(best) < k:
            missing = max(min(best[0] * FLOOR_VOTE_MISSING_FACTOR, max_radius), best[-1])
            best.extend([missing] * (k - len(best)))
        scores[key] = FloorScore(key, floor_names[key], _rank_score(best), len(distances), known[key], tuple(best))
    return scores, any_floor


def _reset_floor_challenger(device: BermudaDevice) -> None:
    device.floor_vote_challenger = None
    device.floor_vote_streak = 0


def nearest_floor(scores: Mapping[str, FloorScore]) -> FloorScore:
    """The floor of the nearest heard scanner (ties to the lowest key). ``scores`` must not be empty."""
    return min(scores.values(), key=lambda s: (s.nearest, s.key))


def vote_reference(current: str | None, scores: Mapping[str, FloorScore]) -> FloorScore:
    """The floor the others must beat: the current floor if anything on it is heard, else the nearest floor."""
    if current is not None and (current_score := scores.get(current)) is not None:
        return current_score
    return nearest_floor(scores)


def beats(challenger: FloorScore, reference: FloorScore) -> bool:
    """Whether ``challenger`` scores more than ``FLOOR_VOTE_MARGIN`` below ``reference`` on the ranks both have."""
    return score_ratio(challenger, reference) < 1.0 - FLOOR_VOTE_MARGIN


def is_unbeaten(floor: FloorScore, scores: Mapping[str, FloorScore]) -> bool:
    """Whether no other floor in ``scores`` beats ``floor``."""
    return not any(other.key != floor.key and beats(other, floor) for other in scores.values())


def best_challenger(reference: FloorScore, scores: Mapping[str, FloorScore]) -> FloorScore | None:
    """
    The floor to move to from ``reference``, or None to stay.

    That is, of the floors that beat ``reference`` and that no floor beats
    themselves (``is_unbeaten``), the one with the lowest ``score_ratio`` to
    ``reference`` (ties to the lowest key, so the result does not depend on
    dict order). Requiring the new floor to be unbeaten is what keeps the vote
    from cycling; see the module docstring.
    """
    best: FloorScore | None = None
    best_ratio = math.inf
    for candidate in scores.values():
        if candidate.key == reference.key:
            continue
        ratio = score_ratio(candidate, reference)
        if ratio >= 1.0 - FLOOR_VOTE_MARGIN:
            continue
        if ratio < best_ratio or (ratio == best_ratio and best is not None and candidate.key < best.key):
            if is_unbeaten(candidate, scores):
                best, best_ratio = candidate, ratio
    return best


def choose_floor(device: BermudaDevice, current: str | None, scores: Mapping[str, FloorScore]) -> str:
    """
    Pick the floor to race on, applying the floor hysteresis.

    ``current`` is the incumbent's floor key (None for no usable incumbent) and
    ``scores`` must not be empty. Updates the device's challenger / streak.

    The *reference* floor is the current one, or (no current floor, or nothing
    on it heard) the floor of the nearest heard scanner. The best floor is
    ``best_challenger``: of the floors that beat the reference and that no
    floor beats, the one that beats it by the most; else the reference. Only
    moving to unbeaten floors keeps the vote from cycling among floors that
    beat each other in a circle (see the module docstring).

    - No current floor: the best floor, at once.
    - The current floor is *beaten* when the best floor is another one: an
      unbeaten floor beats it, or nothing on it is heard at all. The streak
      counts consecutive beaten refreshes, whichever floor is best; the switch
      then goes to that refresh's best floor (with nothing heard on the
      current floor: an unbeaten floor beating the nearest floor, else the
      nearest floor). So two floors taking turns at being best still unseat a
      current floor that both clearly beat. A current floor beaten only by
      floors that are beaten themselves is not beaten.
    """
    reference = vote_reference(current, scores)
    challenger = best_challenger(reference, scores)
    best = challenger.key if challenger is not None else reference.key
    if current is None:
        _reset_floor_challenger(device)
        return best
    if best == current:
        _reset_floor_challenger(device)
        return current

    device.floor_vote_challenger = best  # this refresh's best, shown in the diag text
    device.floor_vote_streak = getattr(device, "floor_vote_streak", 0) + 1
    if device.floor_vote_streak >= FLOOR_VOTE_CYCLES:
        _reset_floor_challenger(device)
        return best
    return current


@dataclass(frozen=True, slots=True)
class FloorVote:
    """
    One refresh's floor vote, as stored in ``device.diag_floor_vote``.

    The summary text is only built when it is read (``str(vote)``, dump_devices,
    or a recorded area switch), not on every refresh of every device.
    """

    scores: Mapping[str, FloorScore]
    chosen: str
    chosen_name: str | None = None
    challenger: str | None = None
    streak: int = 0

    def summary(self, limit: int | None = None) -> str:
        """
        Summarise the vote, eg ``First Floor* 4.67 (3/12), Basement 5.33 (3/7); challenger Basement 1/3``.

        The chosen floor comes first. A chosen floor with nothing heard (it can
        only be the current floor, held during the streak) is shown as
        ``chosen_name* -``. The other floors follow in the order the vote sees
        them: by ``score_ratio`` to the chosen floor (or, if that has nothing
        heard, to the nearest floor), so the floors that beat or nearly beat it
        come first, not the floors with the lowest score of their own (those are
        not comparable across floors of different sizes). ``limit`` keeps that
        many floors, the chosen one included. A floor compared on fewer ranks
        than either floor shows gets the compared scores too, eg
        ``Garages 2.40 (2/2) [top 2: 2.40 vs 2.50]``.
        """
        scores = self.scores
        chosen = self.chosen
        if not scores:
            return f"{self.chosen_name or chosen}* -"
        reference = scores.get(chosen) or nearest_floor(scores)
        others = sorted(
            (s for s in scores.values() if s.key != chosen),
            key=lambda s: (score_ratio(s, reference), s.key),
        )
        if limit is not None:
            others = others[: max(limit - 1, 0)]
        ranked = [scores[chosen], *others] if chosen in scores else others
        parts = []
        for s in ranked:
            part = f"{s.name}{'*' if s.key == chosen else ''} {s.score:.2f} ({s.heard}/{s.known})"
            if s is not reference:
                k = compared_on(s, reference)
                if 0 < k < max(len(s.ranks), len(reference.ranks)):
                    part += f" [top {k}: {s.score_on(k):.2f} vs {reference.score_on(k):.2f}]"
            parts.append(part)
        if chosen not in scores:
            parts.insert(0, f"{self.chosen_name or chosen}* -")
        text = ", ".join(parts)
        if self.challenger is not None and self.challenger in scores:
            text += f"; challenger {scores[self.challenger].name} {self.streak}/{FLOOR_VOTE_CYCLES}"
        return text

    def __str__(self) -> str:
        """The full summary."""
        return self.summary()


def floor_vote_policy(
    device: BermudaDevice,
    incumbent: BermudaAdvert | None,
    candidates: Iterable[BermudaAdvert],
    max_radius: float,
    nowstamp: float,
    *,
    floor_roster: Mapping[str, int] | None = None,
) -> tuple[BermudaAdvert | None, Iterable[BermudaAdvert]]:
    """
    Candidate policy: choose the floor by group evidence, then race only on that floor.

    Returns the incumbent (None if it is on another floor) and the chosen floor's
    adverts. Returns its inputs unchanged when there is nothing to vote on.
    """
    candidates = list(candidates)
    scores, any_floor = score_floors(candidates, max_radius, nowstamp, floor_roster)
    if not any_floor or not scores:
        # No floors (the race alone decides, exactly as without the option), or
        # nothing fresh enough to vote with (the race will keep the incumbent).
        _reset_floor_challenger(device)
        device.diag_floor_vote = None
        return incumbent, candidates

    # An incumbent the race would not defend (no distance or no area) gives no current floor.
    current = current_name = None
    if incumbent is not None and incumbent.rssi_distance is not None and incumbent.area_id is not None:
        current = floor_key(incumbent)
        current_name = NO_FLOOR_NAME if current == NO_FLOOR else getattr(incumbent.scanner_device, "floor_name", None)
    chosen = choose_floor(device, current, scores)
    device.diag_floor_vote = FloorVote(
        scores, chosen, current_name, getattr(device, "floor_vote_challenger", None), device.floor_vote_streak
    )

    if incumbent is not None and floor_key(incumbent) != chosen:
        incumbent = None  # a leader on another floor must not defend its area
    return incumbent, [advert for advert in candidates if floor_key(advert) == chosen]


def floor_switch_tests(
    device: BermudaDevice,
    old: BermudaAdvert,
    new: BermudaAdvert,
    nowstamp: float,
) -> AreaTests:
    """
    Build the AreaTests for a floor-vote switch: the unseated incumbent vs the winner.

    Filled in like the race fills its tests, with ``inf`` for a missing distance.
    """
    tests = AreaTests()
    tests.device = device.name
    tests.same_area = old.area_id == new.area_id
    tests.areas = (old.area_name or "", new.area_name or "")
    tests.scannername = (old.name, new.name)
    old_distance = old.rssi_distance if old.rssi_distance is not None else float("inf")
    new_distance = new.rssi_distance if new.rssi_distance is not None else float("inf")
    tests.distance = (old_distance, new_distance)
    tests.last_ad_age = (
        nowstamp - old.scanner_device.last_seen,
        nowstamp - new.scanner_device.last_seen,
    )
    tests.this_ad_age = (nowstamp - old.stamp, nowstamp - new.stamp)
    if old.rssi_distance is not None and new.rssi_distance is not None and old.rssi_distance + new.rssi_distance > 0:
        tests.pcnt_diff = abs(new.rssi_distance - old.rssi_distance) / ((new.rssi_distance + old.rssi_distance) / 2)
    tests.reason = FLOOR_VOTE_REASON
    return tests
