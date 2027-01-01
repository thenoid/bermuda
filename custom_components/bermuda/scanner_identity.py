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

    Attributes:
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


def resolve_scanner_entries(
    stored: Mapping[str, Any] | None,
    scanners: Iterable[Any],
    *,
    unique_ids: Mapping[str, Any] | None = None,
) -> dict[str, ScannerMatch]:
    """
    Match the entries of an address-keyed mapping to current scanners.

    Args:
        stored: ``{stored address: value}``. ``None`` is treated as empty.
        scanners: the current scanner objects (see the module docstring).
        unique_ids: optional ``{stored address: unique_id}``. When given it
            is the only source of stored unique_ids; when omitted, a mapping
            value's ``"unique_id"`` item is used.

    Returns:
        ``{stored key: ScannerMatch}`` for every entry that resolved. Entries
        that did not resolve are absent, and must be kept by the caller.

    """
    if not stored:
        return {}
    if not isinstance(unique_ids, Mapping):
        unique_ids = None

    current = []
    for scanner in scanners:
        if (address := normalise_address(getattr(scanner, "address", None))) is not None:
            scanner_uid = normalise_address(getattr(scanner, "unique_id", None))
            current.append((address, scanner, scanner_uid, scanner_identifiers(scanner)))

    candidates: list[tuple[int, str, str, str, str, Any]] = []
    for key, value in stored.items():
        if (key_norm := normalise_address(key)) is None:
            continue
        uid = _stored_unique_id(key, value, unique_ids)
        entry_ids = {key_norm} if uid is None else {key_norm, uid}
        for address, scanner, scanner_uid, scanner_ids in current:
            if key_norm == address:
                method = MATCH_ADDRESS
            elif uid is not None and uid == scanner_uid:
                method = MATCH_UNIQUE_ID
            elif entry_ids & scanner_ids:
                method = MATCH_IDENTIFIER
            else:
                continue
            candidates.append((_MATCH_RANK[method], key_norm, address, key, method, scanner))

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


def merge_scanner_values(
    stored: Mapping[str, Any] | None,
    updates: Mapping[str, Any],
    scanners: Iterable[Any],
    *,
    unique_ids: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    """
    Merge edits for current scanners into an address-keyed mapping, losing nothing else.

    Args:
        stored: the saved ``{address: value}`` mapping (not modified).
        updates: ``{current scanner address: new value}``. A value of
            ``None`` deletes that scanner's entry. Addresses that are not
            current scanners are ignored.
        scanners: the current scanner objects.
        unique_ids: the saved ``{address: unique_id}`` mapping, if the
            setting keeps its identities separately (not modified).

    Returns:
        ``(merged, merged_unique_ids)``, both new dicts:

        - entries for scanners not in ``updates`` (including offline and
          unknown scanners) are kept verbatim;
        - an updated scanner's value is stored under its current address,
          and any entry that resolved to it under an older address is
          removed, so the setting is re-keyed rather than duplicated;
        - ``merged_unique_ids`` is ``unique_ids`` (or empty) with the same
          removals, plus ``{current address: scanner_unique_id(scanner)}``
          for every updated scanner that was not deleted. Callers that store
          the unique_id inside the value can ignore it.

    """
    stored = dict(stored or {})
    merged_ids: dict[str, str] = dict(unique_ids) if isinstance(unique_ids, Mapping) else {}
    scanners = list(scanners)
    by_address = {
        address: scanner
        for scanner in scanners
        if (address := normalise_address(getattr(scanner, "address", None))) is not None
    }
    matches = resolve_scanner_entries(stored, scanners, unique_ids=unique_ids)
    keys_by_address: dict[str, list[str]] = {}
    for key, match in matches.items():
        keys_by_address.setdefault(match.address, []).append(key)

    for raw_address, value in updates.items():
        address = normalise_address(raw_address)
        if address is None or (scanner := by_address.get(address)) is None:
            continue
        # Also drop any un-normalised spelling of the current address.
        for key in [*keys_by_address.get(address, []), *(k for k in stored if normalise_address(k) == address)]:
            stored.pop(key, None)
            merged_ids.pop(key, None)
        if value is None:
            continue
        stored[address] = value
        if (uid := scanner_unique_id(scanner)) is not None:
            merged_ids[address] = uid
    return stored, merged_ids
