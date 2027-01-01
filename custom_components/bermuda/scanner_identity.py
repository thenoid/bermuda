"""
Resolve per-scanner settings to the scanners that exist right now.

Bermuda stores per-scanner settings (RSSI offsets, and later scanner
positions) in the config entry options, keyed by the scanner's address.
A scanner's address is not guaranteed to be stable: as of ESPHome 2025.3
proxies report their BLE MAC instead of their WiFi MAC, so the same
physical proxy shows up under a new address and a setting keyed by the old
one is silently lost.

A scanner's ``unique_id`` survives that change (see
``BermudaDevice.async_as_scanner_resolve_device_entries``: it is the
ESPHome / Shelly integration's MAC when there is one), and the scanner also
knows its ``address_ble_mac`` and ``address_wifi_mac``. This module matches
stored entries to current scanners using those, so that a setting follows
the physical scanner.

This module is pure: it imports nothing from Home Assistant and works on
any objects with the scanner attributes below (a real ``BermudaDevice`` or
a ``SimpleNamespace`` in tests).

Scanner objects
    Anything with an ``address`` attribute. ``unique_id``,
    ``address_ble_mac`` and ``address_wifi_mac`` are optional and read with
    ``getattr``; ``None`` or missing values are ignored.

Stored mappings
    ``{address: value}``, where ``address`` is whatever was the scanner's
    address when the value was saved. The identity used for the fallback
    match is, in order of preference:

    - ``unique_ids[address]`` when a ``unique_ids`` mapping is passed (this
      is how ``CONF_RSSI_OFFSETS`` works: its identities live in the
      parallel ``CONF_SCANNER_IDENTITIES`` option, so the offsets keep their
      old ``{address: number}`` shape);
    - otherwise ``value["unique_id"]`` when the value is a mapping (this is
      the shape planned for ``CONF_SCANNER_POSITIONS``:
      ``{address: {"x": .., "y": .., "unique_id": ..}}``);
    - the stored address itself is always tried too, which also rescues
      entries saved before any unique_id was stored (an ESPHome proxy's old
      key is its WiFi MAC, which is its ``unique_id`` now).

Matching rules (see ``resolve_scanner_entries``)
    1. An entry whose address equals a current scanner's address (after
       normalisation) belongs to that scanner.
    2. Otherwise an entry belongs to a scanner if its stored unique_id
       equals the scanner's ``unique_id``.
    3. Otherwise an entry belongs to a scanner if any of its identities
       (stored unique_id or stored address) equals any of the scanner's
       identifiers (``address``, ``unique_id``, ``address_ble_mac``,
       ``address_wifi_mac``).

    Each entry resolves to at most one scanner, and each scanner to at most
    one entry: better rules win, so an exact address match always beats a
    fallback match, and ties are broken by normalised address so the result
    is deterministic. Entries that match no current scanner are simply not
    in the result; callers must keep them in storage (the scanner may just
    be offline).

Typical use::

    # Reading: compute once when the scanner set or options change.
    offsets = remap_to_current_scanners(
        options[CONF_RSSI_OFFSETS], scanners, unique_ids=options[CONF_SCANNER_IDENTITIES]
    )
    offset = offsets.get(scanner.address, 0)

    # Writing: merge edits without losing offline scanners.
    new_offsets, new_ids = merge_scanner_values(
        options[CONF_RSSI_OFFSETS], {scanner.address: 5}, scanners,
        unique_ids=options[CONF_SCANNER_IDENTITIES],
    )
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from .util import mac_norm

MATCH_ADDRESS = "address"
"""The stored address is the scanner's current address."""
MATCH_UNIQUE_ID = "unique_id"
"""The stored unique_id is the scanner's unique_id."""
MATCH_IDENTIFIER = "identifier"
"""A stored identity equals one of the scanner's other identifiers."""

_MATCH_RANK = {MATCH_ADDRESS: 0, MATCH_UNIQUE_ID: 1, MATCH_IDENTIFIER: 2}


@dataclass(frozen=True, slots=True)
class ScannerMatch:
    """
    One stored entry resolved to one current scanner.

    Fields:
        key: the entry's key exactly as it appears in the stored mapping.
        scanner: the current scanner object the entry belongs to.
        address: the scanner's current address, normalised. Use this as the
            key when re-saving the entry.
        method: how it matched: MATCH_ADDRESS, MATCH_UNIQUE_ID or
            MATCH_IDENTIFIER.

    """

    key: str
    scanner: Any
    address: str
    method: str


def normalise_address(address: Any) -> str | None:
    """Return a MAC-like identifier in lowercase ``xx:xx:..`` form, or None if empty/not a string."""
    if not isinstance(address, str) or not address:
        return None
    return mac_norm(address)


def scanner_identifiers(scanner: Any) -> set[str]:
    """Return every normalised identifier a scanner is known by (address, unique_id, BLE and WiFi MACs)."""
    ids = set()
    for attr in ("address", "unique_id", "address_ble_mac", "address_wifi_mac"):
        if (norm := normalise_address(getattr(scanner, attr, None))) is not None:
            ids.add(norm)
    return ids


def scanner_unique_id(scanner: Any) -> str | None:
    """
    Return the identity to store alongside a per-scanner setting.

    This is the scanner's normalised ``unique_id``, which is stable across
    the ESPHome BLE/WiFi MAC switch, falling back to its address.
    """
    return normalise_address(getattr(scanner, "unique_id", None)) or normalise_address(
        getattr(scanner, "address", None)
    )


def _stored_unique_id(key: str, value: Any, unique_ids: Mapping[str, Any] | None) -> str | None:
    if unique_ids is not None:
        return normalise_address(unique_ids.get(key))
    if isinstance(value, Mapping):
        return normalise_address(value.get("unique_id"))
    return None


_Current = tuple[str, Any, str | None, set[str]]
"""A current scanner, prepared: (normalised address, scanner, normalised unique_id, identifiers)."""


def _prepare_scanners(scanners: Iterable[Any]) -> list[_Current]:
    current = []
    for scanner in scanners:
        if (address := normalise_address(getattr(scanner, "address", None))) is not None:
            scanner_uid = normalise_address(getattr(scanner, "unique_id", None))
            current.append((address, scanner, scanner_uid, scanner_identifiers(scanner)))
    return current


class _Scanners:
    """
    The current scanners, prepared once, indexed by every identifier they are known by.

    A stored entry can only match a scanner that has the entry's key or stored
    unique_id among its identifiers (the address and unique_id are identifiers
    too), so :meth:`candidates` finds every scanner an entry could match with
    two dict lookups instead of a scan of all scanners. That keeps a resolve
    O(entries + scanners) rather than O(entries x scanners).
    """

    __slots__ = ("by_identifier", "current")

    def __init__(self, scanners: Iterable[Any]) -> None:
        self.current = _prepare_scanners(scanners)
        self.by_identifier: dict[str, list[int]] = {}
        for position, cur in enumerate(self.current):
            for identifier in cur[3]:
                self.by_identifier.setdefault(identifier, []).append(position)

    def candidates(self, identity: tuple[str, str | None]) -> list[_Current]:
        """The scanners ``identity`` could match, in the order they were given (so ties break as before)."""
        key_norm, uid = identity
        positions: Iterable[int] = self.by_identifier.get(key_norm, ())
        if uid is not None and uid != key_norm and (more := self.by_identifier.get(uid)):
            positions = sorted({*positions, *more})
        current = self.current
        return [current[position] for position in positions]


def _entry_identity(key: Any, value: Any, unique_ids: Mapping[str, Any] | None) -> tuple[str, str | None] | None:
    """Return ``(normalised key, normalised stored unique_id)`` for a stored entry, or None for a junk key."""
    if (key_norm := normalise_address(key)) is None:
        return None
    return key_norm, _stored_unique_id(key, value, unique_ids)


def _match_method(identity: tuple[str, str | None], current: _Current) -> str | None:
    """How a stored entry matches a current scanner (MATCH_*), or None if it does not."""
    key_norm, uid = identity
    address, _scanner, scanner_uid, scanner_ids = current
    if key_norm == address:
        return MATCH_ADDRESS
    if uid is not None and uid == scanner_uid:
        return MATCH_UNIQUE_ID
    if key_norm in scanner_ids or (uid is not None and uid in scanner_ids):
        return MATCH_IDENTIFIER
    return None


def resolve_scanner_entries(
    stored: Mapping[str, Any] | None,
    scanners: Iterable[Any],
    *,
    unique_ids: Mapping[str, Any] | None = None,
) -> dict[str, ScannerMatch]:
    """
    Match the entries of an address-keyed mapping to current scanners.

    Inputs:
        stored: ``{stored address: value}``. ``None`` is treated as empty.
        scanners: the current scanner objects (see the module docstring).
        unique_ids: optional ``{stored address: unique_id}``. When given it
            is the only source of stored unique_ids; when omitted, a mapping
            value's ``"unique_id"`` item is used.

    Result:
        ``{stored key: ScannerMatch}`` for every entry that resolved. Entries
        that did not resolve are absent, and must be kept by the caller.

    """
    if not stored:
        return {}
    if not isinstance(unique_ids, Mapping):
        unique_ids = None
    return _resolve(stored, _Scanners(scanners), unique_ids)


def _resolve(
    stored: Mapping[str, Any],
    index: _Scanners,
    unique_ids: Mapping[str, Any] | None,
) -> dict[str, ScannerMatch]:
    """:func:`resolve_scanner_entries` on prepared scanners (``unique_ids`` already checked)."""
    candidates: list[tuple[int, str, str, str, str, Any]] = []
    for key, value in stored.items():
        if (identity := _entry_identity(key, value, unique_ids)) is None:
            continue
        candidates.extend(
            (_MATCH_RANK[method], identity[0], cur[0], key, method, cur[1])
            for cur in index.candidates(identity)
            if (method := _match_method(identity, cur)) is not None
        )

    # Best rule first, then deterministic by normalised stored key and scanner address.
    candidates.sort(key=lambda item: item[:4])
    result: dict[str, ScannerMatch] = {}
    taken_scanners: set[str] = set()
    for _rank, _key_norm, address, key, method, scanner in candidates:
        if key in result or address in taken_scanners:
            continue
        result[key] = ScannerMatch(key=key, scanner=scanner, address=address, method=method)
        taken_scanners.add(address)
    return result


def remap_to_current_scanners(
    stored: Mapping[str, Any] | None,
    scanners: Iterable[Any],
    *,
    unique_ids: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Return ``{current scanner address: stored value}`` for the entries that resolve.

    Arguments are as for ``resolve_scanner_entries``. Keys are normalised
    current addresses, so look up with ``scanner.address``. Scanners with no
    entry are absent; use ``.get(address, default)``.
    """
    return {
        match.address: stored[key]  # type: ignore[index]
        for key, match in resolve_scanner_entries(stored, scanners, unique_ids=unique_ids).items()
    }


def _claimed_by(
    key: Any,
    value: Any,
    cur: _Current,
    index: _Scanners,
    unique_ids: Mapping[str, Any] | None,
) -> bool:
    """
    Whether a stored entry could belong to ``cur``, now or once better entries are gone.

    True if the entry matches ``cur`` by any rule and no other current scanner
    matches it by a strictly better rule (an entry saved under another current
    scanner's exact address stays that scanner's).
    """
    if (identity := _entry_identity(key, value, unique_ids)) is None:
        return False
    if (method := _match_method(identity, cur)) is None:
        return False
    rank = _MATCH_RANK[method]
    for other in index.candidates(identity):
        if other[0] != cur[0] and (m := _match_method(identity, other)) is not None and _MATCH_RANK[m] < rank:
            return False
    return True


class _Resolution:
    """
    :func:`_resolve` of a mapping that a merge is editing in place, computed only when it is stale.

    The merge resolves the mapping several times per updated scanner, often with
    no edit in between (the end of one update and the start of the next), so the
    last result is reused until :meth:`invalidate` is called. Every change to the
    mapping or to its unique_ids must be followed by ``invalidate()``.
    """

    __slots__ = ("_result", "index", "stored", "unique_ids")

    def __init__(self, stored: Mapping[str, Any], index: _Scanners, unique_ids: Mapping[str, Any] | None) -> None:
        self.stored = stored
        self.index = index
        self.unique_ids = unique_ids
        self._result: dict[str, ScannerMatch] | None = None

    def get(self) -> dict[str, ScannerMatch]:
        """The resolution of the mapping as it is now."""
        if self._result is None:
            self._result = _resolve(self.stored, self.index, self.unique_ids)
        return self._result

    def invalidate(self) -> None:
        """Forget the cached result (the mapping or its unique_ids changed)."""
        self._result = None


def _owned_by_others(
    stored: Mapping[str, Any],
    resolution: _Resolution,
    cur: _Current,
    unique_ids: Mapping[str, Any] | None,
) -> dict[str, ScannerMatch]:
    """
    The entries ``cur`` matches that resolve to another scanner, and that editing ``cur`` must leave alone.

    That is every such entry unless ``cur`` matches it by a strictly better
    rule (then it is ``cur``'s stale entry, which the other scanner only got
    because ``cur`` had a better one). Two scanners can match one entry by the
    same rule, so ``_claimed_by`` alone would take a tied entry from the
    scanner it resolves to. Entries ``cur`` does not match are never touched.
    """
    owned = {}
    for key, match in resolution.get().items():
        if match.address == cur[0] or (identity := _entry_identity(key, stored[key], unique_ids)) is None:
            continue
        if (method := _match_method(identity, cur)) is not None and _MATCH_RANK[method] >= _MATCH_RANK[match.method]:
            owned[key] = match
    return owned


def _drop_entries_of(
    stored: dict[str, Any],
    merged_ids: dict[str, str],
    cur: _Current,
    *,
    resolution: _Resolution,
    unique_ids: Mapping[str, Any] | None,
    keep: set[str],
) -> None:
    """Remove, in place, every entry ``cur`` could claim or that resolves to it, except those in ``keep``."""
    # Repeat until nothing resolves to this scanner: removing its best entry
    # can let the resolver hand it an entry it could only claim because a
    # better-matching scanner already had one.
    while True:
        resolved = resolution.get()
        index = resolution.index
        doomed = {
            *(key for key, val in stored.items() if _claimed_by(key, val, cur, index, unique_ids)),
            *(key for key, match in resolved.items() if match.address == cur[0]),
        } - keep
        if not doomed:
            return
        for key in doomed:
            stored.pop(key)
            merged_ids.pop(key, None)
        resolution.invalidate()


def merge_scanner_values(
    stored: Mapping[str, Any] | None,
    updates: Mapping[str, Any],
    scanners: Iterable[Any],
    *,
    unique_ids: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    """
    Merge edits for current scanners into an address-keyed mapping, losing nothing else.

    Inputs:
        stored: the saved ``{address: value}`` mapping (not modified).
        updates: ``{current scanner address: new value}``. A value of
            ``None`` deletes that scanner's entry. Addresses that are not
            current scanners are ignored.
        scanners: the current scanner objects.
        unique_ids: the saved ``{address: unique_id}`` mapping, if the
            setting keeps its identities separately (not modified).

    Result:
        ``(merged, merged_unique_ids)``, both new dicts:

        - entries for scanners not in ``updates`` (including offline and
          unknown scanners) are kept verbatim;
        - for an updated or deleted scanner, *every* stored entry that matches
          it by any rule (current address in any spelling, stored unique_id,
          BLE/WiFi MAC, or stored address as identity) is removed, unless
          another current scanner matches that entry by a strictly better
          rule, or the entry resolved to another scanner before the edit
          (two scanners can match one entry by the same rule) and the edited
          scanner does not match it by a strictly better rule. Resolution
          picks only one entry per scanner, so a stale entry under an old
          address would otherwise be left behind, and come back as the
          scanner's value once the newer entry is deleted;
        - an entry kept that way normally keeps its key too. If the edit
          would make it resolve elsewhere (the resolver is greedy, so once
          the edited scanner's own entries are gone it can be handed a tied
          entry), it is re-keyed under the current address of the scanner
          it resolved to, with that scanner's value unchanged, so every
          other current scanner resolves to the same value as before;
        - an updated scanner's value is then stored under its current
          address, so the setting is re-keyed rather than duplicated;
        - ``merged_unique_ids`` is ``unique_ids`` (or empty) with the same
          keys removed, plus ``{current address: scanner_unique_id(scanner)}``
          for every updated scanner that was not deleted. Callers that store
          the unique_id inside the value can ignore it.

        After a deletion, no remaining entry resolves to the deleted scanner.

    """
    stored = dict(stored or {})
    merged_ids: dict[str, str] = dict(unique_ids) if isinstance(unique_ids, Mapping) else {}
    # Look identities up in the mapping as it is being edited, or in the values.
    lookup_ids = merged_ids if isinstance(unique_ids, Mapping) else None
    # Prepared and indexed once: the scanners do not change during the merge.
    index = _Scanners(scanners)
    by_address = {cur[0]: cur for cur in index.current}
    resolution = _Resolution(stored, index, lookup_ids)

    for raw_address, value in updates.items():
        address = normalise_address(raw_address)
        if address is None or (cur := by_address.get(address)) is None:
            continue
        others = _owned_by_others(stored, resolution, cur, lookup_ids)
        keep_own = False
        while True:
            # On a second pass, this scanner's new value is already in place. Keeping it only
            # saves dropping and re-adding it below (the result differs in key order alone).
            keep = set(others) | ({address} if keep_own else set())
            _drop_entries_of(stored, merged_ids, cur, resolution=resolution, unique_ids=lookup_ids, keep=keep)
            if value is not None:
                stored[address] = value
                if (uid := scanner_unique_id(cur[1])) is not None:
                    merged_ids[address] = uid
                resolution.invalidate()
            # The greedy resolver can hand another scanner's entry to this one
            # once this one's own entries are gone (say, after a delete, an
            # entry both match by the same rule). Re-key such an entry under
            # its owner's address, where nothing else can take it, and check
            # again.
            resolved = resolution.get()
            moved = False
            for key, match in list(others.items()):
                if ((now := resolved.get(key)) is not None and now.address == match.address) or (
                    match.address in stored
                ):
                    continue
                stored[match.address] = stored.pop(key)
                uid = merged_ids.pop(key, None) or scanner_unique_id(match.scanner)
                if uid is not None:
                    merged_ids[match.address] = uid
                del others[key]
                moved = True
            if moved:
                resolution.invalidate()
            else:
                break
            keep_own = value is not None
    return stored, merged_ids
