"""Tests for per-scanner settings surviving a scanner address change (scanner_identity.py)."""

from __future__ import annotations

import logging
import random
import time
from types import MethodType, SimpleNamespace
from unittest.mock import MagicMock

import pytest
from bleak.backends.scanner import AdvertisementData
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.bermuda.bermuda_advert import BermudaAdvert
from custom_components.bermuda.bermuda_device import BermudaDevice
from custom_components.bermuda.const import CONF_ATTENUATION
from custom_components.bermuda.const import CONF_REF_POWER
from custom_components.bermuda.const import CONF_RSSI_OFFSETS
from custom_components.bermuda.const import CONF_SCANNER_IDENTITIES
from custom_components.bermuda.const import DOMAIN
from custom_components.bermuda.const import NAME
from custom_components.bermuda.coordinator import BermudaDataUpdateCoordinator
from custom_components.bermuda.scanner_identity import MATCH_ADDRESS
from custom_components.bermuda.scanner_identity import MATCH_IDENTIFIER
from custom_components.bermuda.scanner_identity import MATCH_UNIQUE_ID
from custom_components.bermuda.scanner_identity import merge_scanner_values
from custom_components.bermuda.scanner_identity import normalise_address
from custom_components.bermuda.scanner_identity import remap_to_current_scanners
from custom_components.bermuda.scanner_identity import resolve_scanner_entries
from custom_components.bermuda.scanner_identity import scanner_identifiers
from custom_components.bermuda.scanner_identity import scanner_unique_id
from custom_components.bermuda.util import rssi_to_metres

from .const import MOCK_CONFIG

# An ESPHome proxy: WiFi MAC ...:02 is its unique_id, BLE MAC ...:04 is what it
# reports since ESPHome 2025.3 (it reported the WiFi MAC before).
WIFI = "aa:bb:cc:dd:ee:02"
BLE = "aa:bb:cc:dd:ee:04"
OTHER = "11:22:33:44:55:66"
OFFLINE = "99:88:77:66:55:44"


def _scanner(address, unique_id=None, ble=None, wifi=None, name=None):
    return SimpleNamespace(
        address=address,
        unique_id=unique_id if unique_id is not None else address,
        address_ble_mac=ble if ble is not None else address,
        address_wifi_mac=wifi,
        name=name or address,
    )


def _proxy_after_esphome_2025_3():
    return _scanner(BLE, unique_id=WIFI, ble=BLE, wifi=WIFI, name="Proxy")


# --- pure resolver ------------------------------------------------------------------------------


def test_exact_address_match():
    scanner = _scanner(OTHER)
    matches = resolve_scanner_entries({OTHER: 5}, [scanner])
    assert matches[OTHER].scanner is scanner
    assert matches[OTHER].method == MATCH_ADDRESS
    assert matches[OTHER].address == OTHER
    assert remap_to_current_scanners({OTHER: 5}, [scanner]) == {OTHER: 5}


def test_address_change_falls_back_to_stored_unique_id():
    """An offset saved under an old address follows the scanner by its unique_id."""
    old_address = "de:ad:be:ef:00:01"
    proxy = _proxy_after_esphome_2025_3()
    matches = resolve_scanner_entries({old_address: 7}, [proxy], unique_ids={old_address: WIFI})
    assert matches[old_address].scanner is proxy
    assert matches[old_address].method == MATCH_UNIQUE_ID
    assert remap_to_current_scanners({old_address: 7}, [proxy], unique_ids={old_address: WIFI}) == {BLE: 7}


def test_legacy_wifi_mac_key_matches_without_stored_unique_id():
    """Offsets saved before unique_ids were stored were keyed by the proxy's WiFi MAC."""
    proxy = _proxy_after_esphome_2025_3()
    matches = resolve_scanner_entries({WIFI: 3}, [proxy], unique_ids={})
    assert matches[WIFI].method == MATCH_IDENTIFIER
    assert remap_to_current_scanners({WIFI: 3}, [proxy], unique_ids={}) == {BLE: 3}


@pytest.mark.parametrize("attr", ["address_ble_mac", "address_wifi_mac"])
def test_stored_unique_id_matches_ble_or_wifi_mac(attr):
    stored_uid = "00:11:22:33:44:55"
    scanner = _scanner("66:77:88:99:aa:bb", unique_id="cc:cc:cc:cc:cc:cc")
    setattr(scanner, attr, stored_uid)
    matches = resolve_scanner_entries({"de:ad:be:ef:00:01": 1}, [scanner], unique_ids={"de:ad:be:ef:00:01": stored_uid})
    assert matches["de:ad:be:ef:00:01"].scanner is scanner
    assert matches["de:ad:be:ef:00:01"].method == MATCH_IDENTIFIER


def test_unique_id_inside_mapping_value():
    """The positions shape, {address: {"x", "y", "unique_id"}}, carries its own unique_id."""
    proxy = _proxy_after_esphome_2025_3()
    stored = {"de:ad:be:ef:00:01": {"x": 1.0, "y": 2.0, "unique_id": WIFI.upper()}}
    assert remap_to_current_scanners(stored, [proxy]) == {BLE: stored["de:ad:be:ef:00:01"]}


def test_no_match_and_empty_inputs():
    scanner = _scanner(OTHER)
    assert resolve_scanner_entries({OFFLINE: 5}, [scanner]) == {}
    assert resolve_scanner_entries({OFFLINE: 5}, [scanner], unique_ids={OFFLINE: "12:12:12:12:12:12"}) == {}
    assert resolve_scanner_entries(None, [scanner]) == {}
    assert resolve_scanner_entries({}, [scanner]) == {}
    assert resolve_scanner_entries({OTHER: 5}, []) == {}
    # Junk keys and scanners without an address are skipped, not raised on.
    assert resolve_scanner_entries({"": 1, None: 2}, [SimpleNamespace(address=None)]) == {}  # type: ignore[dict-item]


def test_normalisation():
    scanner = _scanner(OTHER)
    assert remap_to_current_scanners({"11-22-33-44-55-66": 5}, [scanner]) == {OTHER: 5}
    assert remap_to_current_scanners({"112233445566": 5}, [scanner]) == {OTHER: 5}
    assert remap_to_current_scanners({OTHER.upper(): 5}, [scanner]) == {OTHER: 5}
    proxy = _proxy_after_esphome_2025_3()
    assert remap_to_current_scanners({"x": 1}, [proxy], unique_ids={"x": "AA-BB-CC-DD-EE-02"}) == {BLE: 1}
    assert normalise_address(None) is None
    assert normalise_address("") is None
    assert normalise_address("AABBCCDDEEFF") == "aa:bb:cc:dd:ee:ff"


def test_exact_match_beats_fallback_and_each_scanner_gets_one_entry():
    """A value saved under the current address wins over a stale one under the old address."""
    proxy = _proxy_after_esphome_2025_3()
    stored = {WIFI: 3, BLE: 8}
    matches = resolve_scanner_entries(stored, [proxy], unique_ids={WIFI: WIFI, BLE: WIFI})
    assert set(matches) == {BLE}
    assert matches[BLE].method == MATCH_ADDRESS
    assert remap_to_current_scanners(stored, [proxy], unique_ids={WIFI: WIFI, BLE: WIFI}) == {BLE: 8}


def test_exactly_matched_entry_is_not_reused_for_another_scanner():
    """An entry that belongs to one scanner by address is not claimed by another via identifiers."""
    owner = _scanner(WIFI)
    # A different scanner that happens to list WIFI as one of its identifiers.
    other = _scanner(OTHER, unique_id=OTHER, wifi=WIFI)
    matches = resolve_scanner_entries({WIFI: 4}, [other, owner])
    assert matches[WIFI].scanner is owner


def test_scanner_identifiers_and_unique_id():
    proxy = _proxy_after_esphome_2025_3()
    assert scanner_identifiers(proxy) == {BLE, WIFI}
    assert scanner_unique_id(proxy) == WIFI
    assert scanner_unique_id(SimpleNamespace(address=OTHER.upper())) == OTHER
    assert scanner_identifiers(SimpleNamespace(address=OTHER)) == {OTHER}


# --- merge helper -------------------------------------------------------------------------------


def test_merge_keeps_offline_entries_and_records_unique_id():
    scanner = _scanner(OTHER, unique_id="0a:0a:0a:0a:0a:0a")
    stored = {OFFLINE: 9, OTHER: 1}
    merged, ids = merge_scanner_values(stored, {OTHER: 4}, [scanner], unique_ids={OFFLINE: OFFLINE})
    assert merged == {OFFLINE: 9, OTHER: 4}
    assert ids == {OFFLINE: OFFLINE, OTHER: "0a:0a:0a:0a:0a:0a"}
    assert stored == {OFFLINE: 9, OTHER: 1}  # inputs untouched


def test_merge_rekeys_an_entry_saved_under_an_old_address():
    old_address = "de:ad:be:ef:00:01"
    proxy = _proxy_after_esphome_2025_3()
    merged, ids = merge_scanner_values(
        {old_address: 7, OFFLINE: 2}, {BLE: 5}, [proxy], unique_ids={old_address: WIFI, OFFLINE: OFFLINE}
    )
    assert merged == {BLE: 5, OFFLINE: 2}
    assert ids == {BLE: WIFI, OFFLINE: OFFLINE}


def test_merge_none_deletes_and_unknown_addresses_are_ignored():
    scanner = _scanner(OTHER)
    merged, ids = merge_scanner_values(
        {OTHER.upper(): 1, OFFLINE: 2}, {OTHER: None, "12:34:56:78:9a:bc": 3}, [scanner], unique_ids=None
    )
    assert merged == {OFFLINE: 2}
    assert ids == {}


@pytest.mark.parametrize(
    ("stored", "unique_ids"),
    [
        # Current entry plus a legacy one under the pre-2025.3 WiFi MAC (no identities stored).
        pytest.param({BLE: 8, WIFI: 3, OFFLINE: 2}, {}, id="legacy-wifi-key"),
        # Current entry plus one under some older address, found by its stored unique_id.
        pytest.param(
            {BLE: 8, "de:ad:be:ef:00:01": 3, OFFLINE: 2},
            {BLE: WIFI, "de:ad:be:ef:00:01": WIFI, OFFLINE: OFFLINE},
            id="stored-unique-id",
        ),
        # Both, plus an un-normalised spelling of the current address.
        pytest.param(
            {BLE.upper(): 9, BLE: 8, WIFI: 3, "de:ad:be:ef:00:01": 1, OFFLINE: 2},
            {"de:ad:be:ef:00:01": WIFI, OFFLINE: OFFLINE},
            id="several-orphans",
        ),
    ],
)
def test_merge_delete_removes_orphans_so_nothing_resurrects(stored, unique_ids):
    """Resolution picks one entry per scanner, so deleting only that one used to bring an orphan back."""
    proxy = _proxy_after_esphome_2025_3()
    merged, ids = merge_scanner_values(stored, {BLE: None}, [proxy], unique_ids=unique_ids)
    assert merged == {OFFLINE: 2}
    assert set(ids) <= {OFFLINE}
    assert remap_to_current_scanners(merged, [proxy], unique_ids=ids) == {}


def test_merge_delete_removes_orphans_in_the_positions_shape():
    """Positions keep the unique_id in the value; an orphan found that way is removed too."""
    proxy = _proxy_after_esphome_2025_3()
    stored = {
        BLE: {"x": 1.0, "y": 2.0, "unique_id": WIFI},
        "de:ad:be:ef:00:01": {"x": 5.0, "y": 6.0, "unique_id": WIFI},
        OFFLINE: {"x": 0.0, "y": 0.0, "unique_id": OFFLINE},
    }
    merged, _ids = merge_scanner_values(stored, {BLE: None}, [proxy])
    assert merged == {OFFLINE: stored[OFFLINE]}
    assert remap_to_current_scanners(merged, [proxy]) == {}


def test_merge_update_removes_orphans():
    proxy = _proxy_after_esphome_2025_3()
    stored = {BLE: 8, WIFI: 3, "de:ad:be:ef:00:01": 1, OFFLINE: 2}
    unique_ids = {BLE: WIFI, "de:ad:be:ef:00:01": WIFI, OFFLINE: OFFLINE}
    merged, ids = merge_scanner_values(stored, {BLE: 5}, [proxy], unique_ids=unique_ids)
    assert merged == {BLE: 5, OFFLINE: 2}
    assert ids == {BLE: WIFI, OFFLINE: OFFLINE}
    # ...so deleting it afterwards leaves nothing behind either.
    merged, ids = merge_scanner_values(merged, {BLE: None}, [proxy], unique_ids=ids)
    assert merged == {OFFLINE: 2}
    assert ids == {OFFLINE: OFFLINE}


def test_merge_keeps_an_entry_another_scanner_owns_by_address():
    """An entry under another current scanner's address stays, even if it matches the edited one loosely."""
    owner = _scanner(WIFI)
    other = _scanner(OTHER, unique_id=OTHER, wifi=WIFI)  # lists WIFI as one of its identifiers
    stored = {WIFI: 4, OTHER: 1}
    merged, _ids = merge_scanner_values(stored, {OTHER: None}, [other, owner], unique_ids={})
    assert merged == {WIFI: 4}
    merged, _ids = merge_scanner_values(stored, {OTHER: 7}, [other, owner], unique_ids={})
    assert merged == {WIFI: 4, OTHER: 7}
    assert remap_to_current_scanners(merged, [other, owner], unique_ids={}) == {WIFI: 4, OTHER: 7}


def test_merge_delete_leaves_nothing_the_resolver_could_hand_back():
    """
    An entry a better-matching scanner does not need can still resolve to the deleted scanner.

    ``shared`` matches ``owner`` by unique_id and ``proxy`` only by identifier, but
    ``owner`` already has an exact entry, so the resolver gives ``shared`` to the
    proxy once the proxy's own entry is gone.
    """
    proxy = _proxy_after_esphome_2025_3()
    owner = _scanner(OTHER, unique_id="0a:0a:0a:0a:0a:0a")
    stored = {BLE: 8, OTHER: 1, WIFI: 3}
    unique_ids = {WIFI: "0a:0a:0a:0a:0a:0a"}
    merged, ids = merge_scanner_values(stored, {BLE: None}, [proxy, owner], unique_ids=unique_ids)
    assert remap_to_current_scanners(merged, [proxy, owner], unique_ids=ids) == {OTHER: 1}
    assert merged == {OTHER: 1}


@pytest.mark.parametrize("edit", [7, None])
def test_merge_keeps_an_entry_that_resolves_to_another_scanner_by_the_same_rule(edit):
    """
    Two scanners can match one entry by the same rule; it stays with the one it resolves to.

    ``shared`` is ``first``'s BLE MAC and ``second``'s WiFi MAC, so both match it
    by identifier and the resolver gives it to ``first`` (lower address). Editing
    ``second`` used to remove it, losing ``first``'s value.
    """
    shared = "aa:bb:cc:dd:ee:10"
    first = _scanner("0a:00:00:00:00:01", ble=shared)
    second = _scanner("0b:00:00:00:00:02", wifi=shared)
    stored = {shared: 5}
    assert remap_to_current_scanners(stored, [first, second], unique_ids={}) == {first.address: 5}

    merged, _ids = merge_scanner_values(stored, {second.address: edit}, [first, second], unique_ids={})
    expected = {shared: 5} if edit is None else {shared: 5, second.address: edit}
    assert merged == expected
    resolved = remap_to_current_scanners(merged, [first, second], unique_ids={})
    assert resolved[first.address] == 5
    assert resolved.get(second.address) == edit


@pytest.mark.parametrize("edit", [7, None])
def test_merge_keeps_a_tied_entry_once_the_edited_scanner_loses_its_own(edit):
    """
    ``shared`` ties between ``first`` (BLE MAC) and ``second`` (WiFi MAC), and
    resolves to ``second`` only because ``first`` has its own exact entry.
    Removing that entry used to let the resolver hand ``shared`` to ``first``,
    and the next pass deleted it, losing ``second``'s value.
    """
    shared = "aa:bb:cc:dd:ee:10"
    first = _scanner("0a:00:00:00:00:01", ble=shared)
    second = _scanner("0b:00:00:00:00:02", wifi=shared)
    scanners = [first, second]
    stored = {shared: 5, first.address: 9}
    assert remap_to_current_scanners(stored, scanners, unique_ids={}) == {first.address: 9, second.address: 5}

    merged, ids = merge_scanner_values(stored, {first.address: edit}, scanners, unique_ids={})
    if edit is None:
        # Left under ``shared`` it would now resolve to ``first``, so it moves to ``second``'s address.
        assert merged == {second.address: 5}
        assert ids == {second.address: second.unique_id}
        assert remap_to_current_scanners(merged, scanners, unique_ids=ids) == {second.address: 5}
    else:
        assert merged == {shared: 5, first.address: 7}  # the tied entry keeps its key
        assert remap_to_current_scanners(merged, scanners, unique_ids=ids) == {first.address: 7, second.address: 5}


@pytest.mark.parametrize("shape", ["unique_ids", "positions"])
def test_merge_never_changes_another_scanners_value(shape):
    """
    Seeded random scanner sets and mappings: after editing or deleting one
    scanner, every other current scanner resolves to the value it had, unless
    that value was an entry the edited scanner matches by a strictly better
    rule (its own stale entry). The edited scanner gets the new value, or
    nothing after a delete.
    """
    pool = [f"aa:00:00:00:00:{i:02x}" for i in range(8)]
    rank = {MATCH_ADDRESS: 0, MATCH_UNIQUE_ID: 1, MATCH_IDENTIFIER: 2}
    for seed in range(1500):
        rng = random.Random(seed)

        def pick(p=0.5, rng=rng):
            return rng.choice(pool) if rng.random() < p else None

        scanners = [
            SimpleNamespace(address=a, unique_id=pick(0.4), address_ble_mac=pick(), address_wifi_mac=pick())
            for a in rng.sample(pool, rng.randint(2, 4))
        ]
        keys = rng.sample(pool, rng.randint(1, 6))
        uids = {k: rng.choice(pool) for k in keys if rng.random() < 0.4}
        if shape == "unique_ids":
            stored, unique_ids = {k: rng.randint(0, 99) for k in keys}, uids
        else:
            stored = {k: {"v": rng.randint(0, 99), **({"unique_id": uids[k]} if k in uids else {})} for k in keys}
            unique_ids = None
        edited = rng.choice(scanners)
        edit = rng.choice([None, {"v": 1000}])

        before = resolve_scanner_entries(stored, scanners, unique_ids=unique_ids)
        merged, ids = merge_scanner_values(stored, {edited.address: edit}, scanners, unique_ids=unique_ids)
        after = remap_to_current_scanners(merged, scanners, unique_ids=ids if unique_ids is not None else None)
        assert after.get(edited.address) == edit, seed
        for key, match in before.items():
            if match.address == edited.address:
                continue
            # How the edited scanner alone would match this entry, if at all.
            mine = resolve_scanner_entries({key: stored[key]}, [edited], unique_ids=unique_ids).get(key)
            if mine is not None and rank[mine.method] < rank[match.method]:
                continue  # the edited scanner's stale entry
            assert after.get(match.address) == stored[key], seed


# --- coordinator and advert ---------------------------------------------------------------------


def _coordinator_with_proxy(options):
    """
    A stand-in coordinator whose bluetooth manager reports one ESPHome proxy by its BLE MAC.

    Uses a real BermudaDevice, whose unique_id (WiFi MAC) comes from the registry stand-in,
    and the real scanner-refresh code path.
    """
    hascanner = MagicMock(source=BLE.upper(), name="Test Proxy")
    hascanner.time_since_last_detection.return_value = 5.0
    coordinator = MagicMock()
    coordinator.options = options
    coordinator._manager.async_current_scanners.return_value = {hascanner}
    coordinator._hascanners = set()
    coordinator._scanner_init_pending = True
    coordinator._rssi_offset_fallback_logged = set()
    coordinator.devices = {}
    coordinator._scanners = set()
    coordinator.scanner_list_add = coordinator._scanners.add
    coordinator.dr = SimpleNamespace(
        async_get_devices=MagicMock(
            return_value=[
                SimpleNamespace(
                    id="proxy-device",
                    name="Proxy",
                    name_by_user=None,
                    area_id="kitchen",
                    connections={("bluetooth", BLE.upper()), ("mac", WIFI)},
                )
            ]
        )
    )

    def _get_or_create_device(address):
        return coordinator.devices.setdefault(address, BermudaDevice(address, coordinator))

    coordinator._get_or_create_device = _get_or_create_device
    for method in ("_refresh_scanners", "_rebuild_scanner_list", "_refresh_scanner_rssi_offsets"):
        setattr(coordinator, method, MethodType(getattr(BermudaDataUpdateCoordinator, method), coordinator))
    return coordinator


def _advert_for(scanner_device, options, rssi=-70):
    parent = MagicMock(spec=BermudaDevice)
    parent.address = "ee:ee:ee:ee:ee:ee"
    parent.ref_power = 0
    parent.name = "tracked"
    parent.name_bt_local_name = None
    advertisement = MagicMock(spec=AdvertisementData)
    advertisement.rssi = rssi
    advertisement.tx_power = None
    advertisement.local_name = None
    advertisement.manufacturer_data = {}
    advertisement.service_data = {}
    advertisement.service_uuids = []
    return BermudaAdvert(parent, advertisement, options, scanner_device)


@pytest.mark.parametrize(
    ("offsets", "identities"),
    [
        # Saved before unique_ids existed, under the pre-2025.3 WiFi MAC address.
        pytest.param({WIFI: 7}, None, id="legacy-wifi-key"),
        # Saved under some older address, with the unique_id recorded alongside.
        pytest.param({"de:ad:be:ef:00:01": 7}, {"de:ad:be:ef:00:01": WIFI}, id="stored-unique-id"),
    ],
)
def test_offset_survives_address_change_at_advert_level(offsets, identities):
    options = {CONF_RSSI_OFFSETS: offsets, CONF_REF_POWER: -59, CONF_ATTENUATION: 3.0}
    if identities is not None:
        options[CONF_SCANNER_IDENTITIES] = identities
    coordinator = _coordinator_with_proxy(options)

    BermudaDataUpdateCoordinator._refresh_scanners(coordinator)

    (proxy,) = coordinator._scanners
    assert proxy.address == BLE
    assert proxy.unique_id == WIFI
    assert proxy.rssi_offset == 7

    advert = _advert_for(proxy, options, rssi=-70)
    assert advert.conf_rssi_offset == 7
    assert advert.rssi_distance_raw == pytest.approx(rssi_to_metres(-70 + 7, -59, 3.0))
    assert advert.to_dict()["conf_rssi_offset"] == 7


def test_offset_exact_address_still_applies_and_unknown_is_zero():
    """Old-format options keyed by the current address load exactly as before."""
    options = {CONF_RSSI_OFFSETS: {BLE: -3, OFFLINE: 11}, CONF_REF_POWER: -59, CONF_ATTENUATION: 3.0}
    coordinator = _coordinator_with_proxy(options)
    BermudaDataUpdateCoordinator._refresh_scanners(coordinator)
    (proxy,) = coordinator._scanners
    assert proxy.rssi_offset == -3
    assert _advert_for(proxy, options).conf_rssi_offset == -3

    coordinator = _coordinator_with_proxy({CONF_RSSI_OFFSETS: {OFFLINE: 11, BLE: "junk"}})
    BermudaDataUpdateCoordinator._refresh_scanners(coordinator)
    (proxy,) = coordinator._scanners
    assert proxy.rssi_offset == 0


@pytest.mark.parametrize("huge", [pytest.param(10**400, id="huge"), pytest.param(-(10**400), id="huge-negative")])
def test_offset_too_large_for_a_float_is_ignored(huge):
    """float() of a huge int raises OverflowError, which must not escape the scanner refresh."""
    coordinator = _coordinator_with_proxy({CONF_RSSI_OFFSETS: {BLE: huge}})
    BermudaDataUpdateCoordinator._refresh_scanners(coordinator)
    (proxy,) = coordinator._scanners
    assert proxy.rssi_offset == 0


def _fallback_logs(caplog):
    return [r for r in caplog.records if r.levelno == logging.INFO and "is matched by" in r.getMessage()]


def test_fallback_matched_offset_is_logged_once_at_info(caplog):
    """An offset that becomes active through a fallback match is announced, once per scanner."""
    caplog.set_level(logging.INFO, logger="custom_components.bermuda")
    coordinator = _coordinator_with_proxy({CONF_RSSI_OFFSETS: {WIFI: 7}})
    BermudaDataUpdateCoordinator._refresh_scanners(coordinator)
    (proxy,) = coordinator._scanners
    assert proxy.rssi_offset == 7
    (record,) = _fallback_logs(caplog)
    assert WIFI in record.getMessage()
    assert BLE in record.getMessage()
    assert MATCH_IDENTIFIER in record.getMessage()

    # Later rebuilds apply it again, quietly.
    BermudaDataUpdateCoordinator._refresh_scanners(coordinator, force=True)
    BermudaDataUpdateCoordinator._refresh_scanner_rssi_offsets(coordinator)
    assert proxy.rssi_offset == 7
    assert len(_fallback_logs(caplog)) == 1


@pytest.mark.parametrize(
    "offsets",
    [
        pytest.param({BLE: 7, WIFI: 3}, id="exact-address"),
        pytest.param({WIFI: 0}, id="fallback-but-zero"),
    ],
)
def test_exact_or_zero_offsets_are_not_announced(caplog, offsets):
    caplog.set_level(logging.INFO, logger="custom_components.bermuda")
    coordinator = _coordinator_with_proxy({CONF_RSSI_OFFSETS: offsets})
    BermudaDataUpdateCoordinator._refresh_scanners(coordinator)
    assert _fallback_logs(caplog) == []


def test_offsets_are_only_resolved_when_the_scanner_list_is_rebuilt():
    coordinator = _coordinator_with_proxy({CONF_RSSI_OFFSETS: {BLE: 2}})
    coordinator._refresh_scanner_rssi_offsets = MagicMock()
    BermudaDataUpdateCoordinator._refresh_scanners(coordinator)  # pending init: forced rebuild
    BermudaDataUpdateCoordinator._refresh_scanners(coordinator)  # unchanged: quick exit
    coordinator._refresh_scanner_rssi_offsets.assert_called_once_with()


async def test_scanner_identities_option_reaches_coordinator(hass: HomeAssistant):
    """The coordinator's options whitelist must not drop CONF_SCANNER_IDENTITIES."""
    options = {CONF_RSSI_OFFSETS: {BLE: 4}, CONF_SCANNER_IDENTITIES: {BLE: WIFI}}
    config_entry = MockConfigEntry(domain=DOMAIN, data=MOCK_CONFIG, options=options, entry_id="test", title=NAME)
    config_entry.add_to_hass(hass)
    await async_setup_component(hass, DOMAIN, {})
    coordinator = config_entry.runtime_data.coordinator
    assert coordinator.options[CONF_RSSI_OFFSETS] == {BLE: 4}
    assert coordinator.options[CONF_SCANNER_IDENTITIES] == {BLE: WIFI}


async def test_scanner_identities_default_when_absent(hass: HomeAssistant):
    """Old-format options (no identities key) still load, with an empty default."""
    config_entry = MockConfigEntry(
        domain=DOMAIN, data=MOCK_CONFIG, options={CONF_RSSI_OFFSETS: {BLE: 4}}, entry_id="test", title=NAME
    )
    config_entry.add_to_hass(hass)
    await async_setup_component(hass, DOMAIN, {})
    coordinator = config_entry.runtime_data.coordinator
    assert coordinator.options[CONF_RSSI_OFFSETS] == {BLE: 4}
    assert coordinator.options[CONF_SCANNER_IDENTITIES] == {}


# --- the index-based rewrite gives the same results as the original ---------------------

_POOL = [f"aa:bb:cc:dd:ee:{i:02x}" for i in range(7)]


def _spelling(rng, mac):
    """The same MAC as a user or integration might have stored it."""
    return rng.choice([mac, mac.upper(), mac.replace(":", "-"), mac.upper().replace(":", "_")])


def _random_identity_case(rng):
    """Random scanners, stored values, unique_ids and updates over a small MAC pool, so rules collide often."""

    def maybe_mac(p_none):
        return None if rng.random() < p_none else _spelling(rng, rng.choice(_POOL))

    scanners = [
        SimpleNamespace(
            address=rng.choice([*_POOL, rng.choice(_POOL).upper(), "hci0", ""]),
            unique_id=maybe_mac(0.3),
            address_ble_mac=maybe_mac(0.5),
            address_wifi_mac=maybe_mac(0.5),
        )
        for _ in range(rng.randint(0, 6))
    ]
    keys = [_spelling(rng, rng.choice(_POOL)) for _ in range(rng.randint(0, 8))]
    keys += rng.choice([[], ["hci0"], ["", "junk"]])
    separate_ids = rng.random() < 0.5
    stored = {}
    for key in keys:
        if separate_ids:
            stored[key] = rng.randint(-5, 5)
        else:
            stored[key] = {"x": rng.randint(0, 9), "unique_id": maybe_mac(0.4)}
    unique_ids = {key: maybe_mac(0.2) for key in keys if rng.random() < 0.7} if separate_ids else None
    updates = {}
    for _ in range(rng.randint(0, 4)):
        target = rng.choice([*(s.address for s in scanners if s.address), rng.choice(_POOL)])
        new = None if rng.random() < 0.3 else ({"x": rng.randint(0, 9)} if not separate_ids else rng.randint(-5, 5))
        updates[_spelling(rng, target) if ":" in target else target] = new
    return scanners, stored, unique_ids, updates


def _matches(result):
    return {key: (m.key, m.address, m.method, id(m.scanner)) for key, m in result.items()}


def test_resolve_and_merge_match_the_reference_on_random_inputs():
    """3000 seeded random cases: the indexed matcher and the cached merge agree exactly with the originals."""
    from . import scanner_identity_reference as reference

    for seed in range(3000):
        rng = random.Random(seed)
        scanners, stored, unique_ids, updates = _random_identity_case(rng)
        assert _matches(resolve_scanner_entries(stored, scanners, unique_ids=unique_ids)) == _matches(
            reference.resolve_scanner_entries(stored, scanners, unique_ids=unique_ids)
        ), seed
        merged = merge_scanner_values(stored, updates, scanners, unique_ids=unique_ids)
        assert merged == reference.merge_scanner_values(stored, updates, scanners, unique_ids=unique_ids), seed
        # Key order too: the options are saved as the merge leaves them.
        expected = reference.merge_scanner_values(stored, updates, scanners, unique_ids=unique_ids)
        assert [list(part) for part in merged] == [list(part) for part in expected], seed


def _many_scanners(count):
    return [
        SimpleNamespace(
            address=f"aa:00:00:00:{i // 256:02x}:{i % 256:02x}",
            unique_id=f"bb:00:00:00:{i // 256:02x}:{i % 256:02x}",
            address_ble_mac=None,
            address_wifi_mac=f"bb:00:00:00:{i // 256:02x}:{i % 256:02x}",
        )
        for i in range(count)
    ]


def test_merge_of_every_scanner_is_fast_with_many_scanners():
    """
    Calibration 2's save updates every scanner at once, on the event loop. 100
    scanners took about 0.4 s with the original (worse than cubic); it is now
    about quadratic, tens of milliseconds.
    """
    scanners = _many_scanners(100)
    identities = {s.address: s.unique_id for s in scanners}
    cases = (
        ({s.address: 3 for s in scanners}, identities),  # saved under the current addresses
        ({s.unique_id: 3 for s in scanners}, {}),  # saved under the old WiFi MACs, no identities
    )
    for stored, unique_ids in cases:
        started = time.thread_time()
        merged, ids = merge_scanner_values(stored, {s.address: 5 for s in scanners}, scanners, unique_ids=unique_ids)
        elapsed = time.thread_time() - started
        assert merged == {s.address: 5 for s in scanners}
        assert ids == identities
        assert elapsed < 0.25


# --- tie-breaks and the re-key pass (each kills a mutant that survived the suite) --------------

SHARED_UID = "cc:cc:cc:cc:cc:cc"
OLD_A = "de:ad:be:ef:00:01"
OLD_B = "de:ad:be:ef:00:02"


def test_tied_entries_resolve_by_stored_key_whatever_their_order():
    """Two stored entries match one scanner by the same rule: the smaller normalised key wins, in any order."""
    proxy = _scanner(BLE, unique_id=SHARED_UID)
    ids = {OLD_A: SHARED_UID, OLD_B: SHARED_UID}
    for stored in ({OLD_B: 2, OLD_A: 1}, {OLD_A: 1, OLD_B: 2}):
        assert list(resolve_scanner_entries(stored, [proxy], unique_ids=ids)) == [OLD_A]


def test_tied_scanners_resolve_by_address_whatever_their_order():
    """The coordinator passes a set of scanners: one entry two scanners match equally goes to the smaller address."""
    low, high = _scanner("aa:00:00:00:00:01", unique_id=SHARED_UID), _scanner("aa:00:00:00:00:03", unique_id=SHARED_UID)
    for scanners in ([low, high], [high, low]):
        match = resolve_scanner_entries({OLD_A: 5}, scanners, unique_ids={OLD_A: SHARED_UID})[OLD_A]
        assert match.address == low.address


def test_edit_removes_a_tied_stale_entry_that_resolved_nowhere():
    """
    An entry the edited scanner matches, tied with another scanner, that resolved to neither is removed.

    Only an entry another scanner matches *strictly* better, or one that resolved to another scanner, is kept.
    """
    one, three = (
        _scanner("aa:00:00:00:00:01", unique_id=SHARED_UID),
        _scanner("aa:00:00:00:00:03", unique_id=SHARED_UID),
    )
    stored = {one.address: 0, OLD_A: 1, OLD_B: 2}
    ids = {OLD_A: SHARED_UID, OLD_B: SHARED_UID}
    before = {key: m.address for key, m in resolve_scanner_entries(stored, [one, three], unique_ids=ids).items()}
    assert before == {one.address: one.address, OLD_A: three.address}  # OLD_B resolves to nobody
    merged, merged_ids = merge_scanner_values(stored, {one.address: 100}, [one, three], unique_ids=ids)
    assert merged == {OLD_A: 1, one.address: 100}
    assert merged_ids == {OLD_A: SHARED_UID, one.address: SHARED_UID}


def test_delete_rekeys_a_tied_entry_to_the_scanner_it_belonged_to():
    """Deleting a scanner's entry must not let the greedy resolver hand it the other scanner's tied entry."""
    low, high = _scanner("aa:00:00:00:00:01", unique_id=SHARED_UID), _scanner("aa:00:00:00:00:03", unique_id=SHARED_UID)
    stored = {low.address: 1, OLD_A: 3}
    ids = {OLD_A: SHARED_UID}
    assert resolve_scanner_entries(stored, [low, high], unique_ids=ids)[OLD_A].address == high.address
    merged, merged_ids = merge_scanner_values(stored, {low.address: None}, [low, high], unique_ids=ids)
    # Left under OLD_A it would now resolve to the deleted scanner; it is re-keyed under its owner instead.
    assert merged == {high.address: 3}
    assert merged_ids == {high.address: SHARED_UID}
    assert remap_to_current_scanners(merged, [low, high], unique_ids=merged_ids) == {high.address: 3}
