"""
Read NeonPlan's stores and match one layout to Home Assistant and Bermuda.

All file access and polygon validation run in the executor. Only the registry
lookups and merge need the live HA objects. Preview and sync use the same merge.
"""

from __future__ import annotations

import asyncio
import json
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.core import SupportsResponse, callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import floor_registry as fr
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.translation import async_get_translations

from . import neonplan
from .const import (
    _LOGGER,
    _LOGGER_SPAM_LESS,
    CONF_LAYOUT_SOURCE,
    CONF_NEONPLAN_OWNED,
    CONF_NEONPLAN_PLAN,
    CONF_ROOM_POLYGONS,
    CONF_SCANNER_POSITIONS,
    DOMAIN,
    LAYOUT_SOURCE_NEONPLAN,
)
from .scanner_identity import (
    merge_scanner_values,
    normalise_address,
    resolve_scanner_entries,
    scanner_identifiers,
    scanner_unique_id,
)

if TYPE_CHECKING:
    from datetime import datetime

    from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse

    from . import BermudaConfigEntry
    from .bermuda_device import BermudaDevice
    from .coordinator import BermudaDataUpdateCoordinator

# NeonPlan stores background images separately. Limit the JSON itself as well
# as the numbers of rooms, points and pins accepted by the parser.
_MAX_STORE_BYTES = 16 * 1024 * 1024
_UNREADABLE = -1
_READ_ERRORS = (OSError, ValueError, RecursionError)
_READ_WARNINGS = {
    "not_installed": "NeonPlan 3D is not installed or has no saved plan.",
    "no_plan": "The selected NeonPlan 3D plan is missing.",
    "unreadable": "Bermuda cannot read the selected NeonPlan 3D plan.",
}
type _PlanStamp = int | tuple[int | None, int | None] | None


async def async_layout_strings(hass: HomeAssistant) -> dict[str, str]:
    """Translated templates shared by the preview, manual editors and admin action."""
    resources = await async_get_translations(hass, hass.config.language, "common", [DOMAIN])
    prefix = f"component.{DOMAIN}.common.layout_"
    return {key.removeprefix(prefix): text for key, text in resources.items() if key.startswith(prefix)}


@dataclass(slots=True)
class LayoutSummary:
    """One read, with counts for the plan alone and merged rows ready to save."""

    state: str
    plan_id: str
    mtime_ns: _PlanStamp = None
    rooms_total: int = 0
    rooms_matched: int = 0
    scanners_placed: int = 0
    scanners_total: int = 0
    positions: dict[str, Any] = field(default_factory=dict)
    polygons: dict[str, Any] = field(default_factory=dict)
    owned: dict[str, list[str]] = field(default_factory=dict)
    problems: list[neonplan.Problem] = field(default_factory=list)
    layout: neonplan.Layout | None = field(default=None, repr=False)

    def layout_options(self) -> dict[str, dict]:
        """Save the rows and their ownership together, both in the flow and on live updates."""
        return {
            CONF_SCANNER_POSITIONS: self.positions,
            CONF_ROOM_POLYGONS: self.polygons,
            CONF_NEONPLAN_OWNED: self.owned,
        }

    def sentences(self, strings: Mapping[str, str]) -> list[str]:
        """Plain problem lines for the options preview and the admin action."""
        if self.state != "ok":
            return [strings[self.state]]
        lines = []
        for problem in self.problems:
            # Keep the cached plan language-independent across previews and service calls.
            params = problem.params.copy()
            template = strings[problem.code]
            if problem.code == "invalid_polygon":
                params["reason"] = strings[params["reason"]]
            elif problem.code == "placement_no_entity" and not params["floor"]:
                params["floor"] = strings["unnamed_floor"]
            elif problem.code == "floor_mismatch":
                params["plan_floor"] = params["plan_floor"] or strings["unnamed_floor"]
                if "linked_floor" in params:
                    template = strings["linked_floor_mismatch"]
            lines.append(template.format(**params))
        return lines

    def response(self, strings: Mapping[str, str]) -> dict[str, Any]:
        """Explicit allowlist for the admin response. Never include the geometry."""
        return {
            "state": self.state,
            "plan_id": self.plan_id,
            "rooms_total": self.rooms_total,
            "rooms_matched": self.rooms_matched,
            "scanners_placed": self.scanners_placed,
            "scanners_total": self.scanners_total,
            "problems": self.sentences(strings),
        }


def _read_store(path: Path) -> dict[str, Any]:
    """Load a bounded, read-only snapshot. Never open a Home Assistant Store for writing."""
    with path.open("rb") as store:
        raw = store.read(_MAX_STORE_BYTES + 1)
    if len(raw) > _MAX_STORE_BYTES:
        raise ValueError
    value = json.loads(raw)
    return value if isinstance(value, dict) else {}


def _mtime(path: Path) -> int | None:
    """Distinguish a missing file from an inaccessible one, including on recovery."""
    try:
        result = path.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        return _UNREADABLE
    return result.st_mtime_ns if stat.S_ISREG(result.st_mode) else _UNREADABLE


def _plan_stamp(path: Path, plan_id: str) -> _PlanStamp:
    """Trashing or restoring a secondary plan changes only the index."""
    stamp = _mtime(path)
    if plan_id == neonplan.MAIN_PLAN:
        return stamp
    return stamp, _mtime(path.with_name(neonplan.PLANS_KEY))


async def async_plan_mtime(hass: HomeAssistant, plan_id: str) -> _PlanStamp:
    """Check the selected plan for changes without opening any files."""
    try:
        path = Path(hass.config.path(".storage", neonplan.building_key(plan_id)))
    except ValueError:
        return _UNREADABLE
    return await hass.async_add_executor_job(_plan_stamp, path, plan_id)


def _list_plans(hass: HomeAssistant) -> tuple[str, list[tuple[str, str]]]:
    """A single-plan installation need not have an index."""
    index = Path(hass.config.path(".storage", neonplan.PLANS_KEY))
    stamp = _mtime(index)
    if stamp is None:
        main = Path(hass.config.path(".storage", neonplan.building_key(neonplan.MAIN_PLAN)))
        main_stamp = _mtime(main)
        if main_stamp is None:
            return "not_installed", []
        if main_stamp == _UNREADABLE:
            return "unreadable", []
        return "ok", neonplan.list_plans(None)
    if stamp == _UNREADABLE:
        return "unreadable", []
    try:
        data = _read_store(index).get("data")
    except _READ_ERRORS:
        data = None
    if not isinstance(data, dict) or not isinstance(data.get("plans"), list):
        return "unreadable", []
    return "ok", neonplan.list_plans(data)


async def async_list_plans(hass: HomeAssistant) -> tuple[str, list[tuple[str, str]]]:
    """Return availability and plan picker choices, excluding the trash."""
    return await hass.async_add_executor_job(_list_plans, hass)


def _read_layout(hass: HomeAssistant, plan_id: str) -> tuple[str, _PlanStamp, neonplan.Layout | None]:
    """Take the stamp before reading so we catch a plan replaced during this read."""
    stamp: _PlanStamp = _UNREADABLE
    try:
        path = Path(hass.config.path(".storage", neonplan.building_key(plan_id)))
        stamp = _plan_stamp(path, plan_id)
        building_stamp = stamp[0] if isinstance(stamp, tuple) else stamp
        # Deleted secondary plans keep their files in NeonPlan's bin for 30 days.
        if plan_id != neonplan.MAIN_PLAN or building_stamp is None:
            state, plans = _list_plans(hass)
            if state != "ok" or building_stamp is None or plan_id not in dict(plans):
                return "no_plan" if state == "ok" else state, stamp, None
        if building_stamp == _UNREADABLE:
            return "unreadable", stamp, None
        building = neonplan.unwrap_building(_read_store(path))
        if building is None:
            return "unreadable", stamp, None
        return "ok", stamp, neonplan.parse_building(building)
    except _READ_ERRORS:
        return "unreadable", stamp, None


def owned_keys(options: Mapping[str, Any], kind: str) -> set[str]:
    """Only explicit ownership allows deletion. Older entries have no ownership record."""
    owned = options.get(CONF_NEONPLAN_OWNED)
    keys = owned.get(kind) if isinstance(owned, Mapping) else None
    if not isinstance(keys, list):
        return set()
    return {key for key in keys if isinstance(key, str)}


def _map_rooms(
    areas: ar.AreaRegistry, layout: neonplan.Layout, summary: LayoutSummary, options: Mapping[str, Any]
) -> list[str]:
    """Replace matched shapes and remove previously owned areas only when the link is gone."""
    saved = options.get(CONF_ROOM_POLYGONS) or {}
    previous = owned_keys(options, "rooms") & saved.keys()
    removed = previous - layout.linked_areas if layout.complete("floors", "rooms", "outdoor") else set()
    summary.polygons = {key: shape for key, shape in saved.items() if key not in removed}
    matched = set()
    for room in layout.rooms:
        area = areas.async_get_area(room.area_id)
        if area is None:
            summary.problems.append(neonplan.Problem("unknown_area", {"name": room.name, "area_id": room.area_id}))
        elif not area.floor_id:
            summary.problems.append(neonplan.Problem("area_no_floor", {"name": room.name}))
        else:
            matched.add(area.id)
            # Like manual shapes, follow the area's current floor instead of pinning it here.
            summary.polygons[area.id] = {"floor_id": None, "points": [list(pt) for pt in room.points]}
    summary.rooms_matched = len(matched)
    # Keep the last usable shape and its ownership through polygon or HA registry errors.
    summary.owned["rooms"] = sorted((previous - removed) | matched)

    def area_name(key: str) -> str:
        return area.name if (area := areas.async_get_area(key)) else key

    kept = [area_name(key) for key in saved.keys() - previous - matched]
    if kept:
        summary.problems.append(neonplan.Problem("manual_rooms", {"names": ", ".join(sorted(kept))}))
    return sorted(area_name(key) for key in removed)


def _check_floor(hass: HomeAssistant, scanner: BermudaDevice, pin: neonplan.Placement, summary: LayoutSummary) -> None:
    """Pins share the same metre frame. Only Home Assistant assigns the scanner's floor."""
    floor_id = getattr(scanner, "floor_id", None)
    if not floor_id and (area_id := getattr(scanner, "area_id", None)):
        if area := ar.async_get(hass).async_get_area(area_id):
            floor_id = area.floor_id
    floors = fr.async_get(hass)
    floor = floors.async_get_floor(floor_id) if floor_id else None
    name = scanner.name or scanner.address
    if floor is None:
        summary.problems.append(neonplan.Problem("scanner_no_floor", {"name": name}))
        return

    # An explicit link takes precedence over names, unless the linked HA floor is gone.
    linked = floors.async_get_floor(pin.ha_floor_id) if pin.ha_floor_id else None
    params = {"name": name, "plan_floor": pin.floor_name, "ha_floor": floor.name}
    if linked is not None:
        if linked.floor_id == floor.floor_id:
            return
        params["linked_floor"] = linked.name
    elif pin.floor_name.casefold() in {s.casefold() for s in (floor.name, *floor.aliases)}:
        return
    summary.problems.append(neonplan.Problem("floor_mismatch", params))


def _map_scanners(
    hass: HomeAssistant,
    scanners: list[BermudaDevice],
    layout: neonplan.Layout,
    summary: LayoutSummary,
    options: Mapping[str, Any],
) -> list[str]:
    """Resolve device ids first, then the other HA device for the same physical proxy."""
    entities, devices = er.async_get(hass), dr.async_get(hass)
    by_device: dict[str, set[str]] = {}
    by_identity: dict[str, set[str]] = {}
    by_address = {address: scanner for scanner in scanners if (address := normalise_address(scanner.address))}
    for address, scanner in by_address.items():
        if entry_id := getattr(scanner, "entry_id", None):
            by_device.setdefault(entry_id, set()).add(address)
        for identity in scanner_identifiers(scanner):
            by_identity.setdefault(identity, set()).add(address)

    pinned = {}
    for pin in layout.placements:
        entity = entities.async_get(pin.entity_id)
        if entity is None:
            summary.problems.append(neonplan.Problem("unknown_entity", {"entity_id": pin.entity_id}))
            continue
        matches = by_device.get(entity.device_id, set()) if entity.device_id else set()
        if not matches and entity.device_id and (device := devices.async_get(entity.device_id)):
            for pair in (*device.connections, *device.identifiers):
                if isinstance(pair, tuple) and len(pair) == 2 and (identity := normalise_address(pair[1])):
                    matches.update(by_identity.get(identity, ()))
        if len(matches) != 1:
            code = "ambiguous_scanner" if matches else "not_scanner"
            summary.problems.append(neonplan.Problem(code, {"entity_id": pin.entity_id}))
            continue
        address = next(iter(matches))
        scanner = by_address[address]
        if address in pinned:
            summary.problems.append(neonplan.Problem("duplicate_scanner", {"name": scanner.name or address}))
            continue
        _check_floor(hass, scanner, pin, summary)
        pinned[address] = {"x": pin.x, "y": pin.y, "unique_id": scanner_unique_id(scanner)}
    summary.scanners_placed = len(pinned)
    missing = sorted(scanner.name or key for key, scanner in by_address.items() if key not in pinned)
    if missing:
        code = "unpinned" if len(missing) == 1 else "unpinned_many"
        summary.problems.append(neonplan.Problem(code, {"names": ", ".join(missing), "count": str(len(missing))}))

    # A pin can move an owned row from its old WiFi key to the current BLE address.
    saved = options.get(CONF_SCANNER_POSITIONS) or {}
    summary.positions, _ = merge_scanner_values(saved, pinned, scanners)
    resolved = resolve_scanner_entries(summary.positions, scanners)
    owned = owned_keys(options, "scanners") & summary.positions.keys()

    # Only a known scanner can lose its pin. Keep offline rows under their
    # stored keys until scanner_identity can resolve them again.
    removed = []
    if layout.complete("floors", "placements", "furniture"):
        for key, match in resolved.items():
            if key in owned and match.address not in pinned:
                del summary.positions[key]
                owned.remove(key)
                removed.append(match.scanner.name or match.address)
    owned.update(pinned)
    summary.owned["scanners"] = sorted(owned)
    kept = [(resolved[key].scanner.name or key) if key in resolved else key for key in summary.positions.keys() - owned]
    if kept:
        summary.problems.append(neonplan.Problem("manual_positions", {"names": ", ".join(sorted(kept))}))
    return sorted(removed)


def _current_scanners(coordinator: BermudaDataUpdateCoordinator) -> list[BermudaDevice]:
    current = getattr(coordinator, "get_scanners", None)
    if current is None:
        current = [coordinator.devices[key] for key in coordinator.scanner_list if key in coordinator.devices]
    return list(current)


def map_layout(
    hass: HomeAssistant,
    coordinator: BermudaDataUpdateCoordinator,
    plan_id: str,
    options: Mapping[str, Any],
    layout: neonplan.Layout,
    *,
    mtime_ns: _PlanStamp = None,
) -> LayoutSummary:
    """Map a parsed plan afresh, including scanners discovered since the last read."""
    scanners = _current_scanners(coordinator)
    summary = LayoutSummary(
        "ok",
        plan_id,
        mtime_ns,
        rooms_total=layout.rooms_total,
        scanners_total=len(scanners),
        problems=list(layout.problems),
        layout=layout,
    )
    removed = _map_rooms(ar.async_get(hass), layout, summary, options)
    removed.extend(_map_scanners(hass, scanners, layout, summary, options))
    if removed:
        summary.problems.append(neonplan.Problem("removed", {"names": ", ".join(removed)}))
    return summary


async def async_read_layout(
    hass: HomeAssistant, coordinator: BermudaDataUpdateCoordinator, plan_id: str, options: Mapping[str, Any]
) -> LayoutSummary:
    """Read, validate and preview the merged layout, without modifying either source."""
    state, stamp, layout = await hass.async_add_executor_job(_read_layout, hass, plan_id)
    if layout is None:
        return LayoutSummary(state, plan_id, stamp, scanners_total=len(_current_scanners(coordinator)))
    return map_layout(hass, coordinator, plan_id, options, layout, mtime_ns=stamp)


class LayoutSync:
    """Keep one config entry's layout and ownership record in sync without a reload."""

    def __init__(
        self, hass: HomeAssistant, entry: BermudaConfigEntry, coordinator: BermudaDataUpdateCoordinator
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._plan_id = coordinator.options[CONF_NEONPLAN_PLAN]
        self._enabled = coordinator.options[CONF_LAYOUT_SOURCE] == LAYOUT_SOURCE_NEONPLAN
        self._lock = asyncio.Lock()
        self._last: LayoutSummary | None = None
        self._pending_options: dict[str, Any] | None = None

    @callback
    def async_start(self) -> None:
        """Register the admin action in both modes, but only watch a plan when opted in."""
        async_register_admin_service(
            self._hass, DOMAIN, "sync_layout", self.async_service, vol.Schema({}), SupportsResponse.OPTIONAL
        )
        self._entry.async_on_unload(self._stop)
        if self._enabled:
            self._entry.async_on_unload(async_track_time_interval(self._hass, self.async_sync, timedelta(minutes=1)))
            self._entry.async_create_background_task(self._hass, self.async_sync(), "Read NeonPlan layout")

    @callback
    def _stop(self) -> None:
        self._enabled = False
        self._hass.services.async_remove(DOMAIN, "sync_layout")

    def consume_layout_update(self) -> bool:
        """Consume exactly our own write. A user save still reloads, even a layout-only edit."""
        pending, self._pending_options = self._pending_options, None
        if pending is not None and self._entry.options == pending:
            return True
        # A reload is about to start. Discard any read still in flight so it
        # cannot overwrite a user's edits or switch of plan.
        self._enabled = False
        return False

    async def async_service(self, call: ServiceCall) -> ServiceResponse:
        """Force a fresh read, including after registry edits that did not touch the plan."""
        summary = await self.async_sync()
        if not call.return_response:
            return None
        return summary.response(await async_layout_strings(self._hass))

    async def async_sync(self, now: datetime | None = None) -> LayoutSummary:
        """Poll on a timer tick, or read unconditionally for setup and the action."""
        async with self._lock:
            if not self._enabled:
                return LayoutSummary("manual", self._plan_id)
            try:
                summary = await self._read(check_mtime=now is not None)
                if not self._enabled:
                    return LayoutSummary("manual", self._plan_id)
                if summary is self._last:
                    return summary
                if summary.state == "ok":
                    self._apply(summary)
                elif self._last is None or self._last.state != summary.state:
                    _LOGGER_SPAM_LESS.warning(
                        f"neonplan_{summary.state}",
                        "%s Keeping the saved layout.",
                        _READ_WARNINGS[summary.state],
                    )
            except Exception:  # noqa: BLE001 - optional source, never fail Bermuda or log plan data
                _LOGGER_SPAM_LESS.warning("neonplan_sync", "Could not sync the NeonPlan layout")
                return LayoutSummary("unreadable", self._plan_id)
            self._last = summary
            return summary

    async def _read(self, *, check_mtime: bool) -> LayoutSummary:
        coordinator = self._coordinator
        last = self._last
        if check_mtime and last is not None and await async_plan_mtime(self._hass, self._plan_id) == last.mtime_ns:
            # Reuse a read failure until the file changes. A usable plan can
            # match new scanners and registry edits without reopening the file.
            if last.layout is None:
                return last
            return map_layout(
                self._hass, coordinator, self._plan_id, coordinator.options, last.layout, mtime_ns=last.mtime_ns
            )
        return await async_read_layout(self._hass, coordinator, self._plan_id, coordinator.options)

    def _apply(self, summary: LayoutSummary) -> None:
        layout = summary.layout_options()
        if all(self._coordinator.options[key] == rows for key, rows in layout.items()):
            # An HA area can change floors without changing its saved outline.
            self._coordinator.refresh_room_floors()
            return
        self._coordinator.apply_layout(layout)
        # HA may call the listener immediately. Arm it first with the exact
        # options we are writing, including all unrelated options unchanged.
        self._pending_options = {**self._entry.options, **layout}
        if not self._hass.config_entries.async_update_entry(self._entry, options=self._pending_options):
            self._pending_options = None
        _LOGGER.info(
            "NeonPlan layout applied: %d scanners placed, %d rooms matched",
            summary.scanners_placed,
            summary.rooms_matched,
        )
