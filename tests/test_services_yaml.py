"""services.yaml and the English service texts describe the services exactly as the code registers them."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import voluptuous as vol
import yaml
from homeassistant.core import HomeAssistant

from custom_components.bermuda.const import DOMAIN

PACKAGE = Path(__file__).resolve().parent.parent / "custom_components" / "bermuda"
SERVICES = {
    "dump_devices",
    "reload_code",
    "record_marker",
    "sync_layout",
    "calibration_capture",
    "calibration_status",
    "calibration_solve",
    "calibration_clear",
}
# Defaults applied in the handler rather than by the schema (call.data.get(key, default)).
HANDLER_DEFAULTS = {
    ("dump_devices", "addresses"): "",
    ("dump_devices", "configured_devices"): False,
    ("dump_devices", "redact"): False,
}


def _services_yaml() -> dict:
    return yaml.safe_load((PACKAGE / "services.yaml").read_text(encoding="utf-8"))


def _en_services() -> dict:
    return json.loads((PACKAGE / "translations" / "en.json").read_text(encoding="utf-8"))["services"]


def _schema_fields(schema) -> dict[str, vol.Marker]:
    if schema is None:
        return {}
    return {str(key): key for key in schema.schema}


@pytest.mark.usefixtures("setup_bermuda_entry")
async def test_services_yaml_matches_the_registered_services(hass: HomeAssistant):
    registered = hass.services.async_services_for_domain(DOMAIN)
    described = _services_yaml()
    assert set(registered) == SERVICES
    assert set(described) == SERVICES
    for name, service in registered.items():
        fields = _schema_fields(service.schema)
        yaml_fields = (described[name] or {}).get("fields") or {}
        assert set(yaml_fields) == set(fields), name
        for key, marker in fields.items():
            spec = yaml_fields[key] or {}
            assert bool(spec.get("required", False)) == isinstance(marker, vol.Required), f"{name}.{key}"
            if marker.default is not vol.UNDEFINED:
                default = marker.default()
                # An empty text default need not be spelled out for the UI.
                if default not in ("", None) or "default" in spec:
                    assert spec.get("default") == default, f"{name}.{key} default"
            elif (name, key) in HANDLER_DEFAULTS:
                assert spec.get("default") == HANDLER_DEFAULTS[name, key], f"{name}.{key} default"
            assert "selector" in spec, f"{name}.{key} has no selector"


def test_every_service_and_field_has_an_english_text():
    described = _services_yaml()
    texts = _en_services()
    assert set(texts) == SERVICES
    for name, spec in described.items():
        text = texts[name]
        assert text.get("name"), name
        assert text.get("description"), name
        yaml_fields = set(((spec or {}).get("fields") or {}).keys())
        assert set(text.get("fields", {})) == yaml_fields, name
        for key, field in text.get("fields", {}).items():
            assert field.get("name"), f"{name}.{key}"
            assert field.get("description"), f"{name}.{key}"
        # Where services.yaml has its own name/description too, they must say the same.
        if spec and spec.get("name"):
            assert spec["name"] == text["name"], name
        if spec and spec.get("description"):
            assert " ".join(spec["description"].split()) == text["description"], name


def test_record_marker_texts_describe_admin_only_and_the_response():
    for description in (
        _services_yaml()["record_marker"]["description"],
        _en_services()["record_marker"]["description"],
    ):
        assert "administrator" in description
        assert "`saved`" in description
        assert "`queued`" in description


def test_every_service_says_it_needs_an_administrator():
    """All of Bermuda's services refuse a non-admin user (automations and scripts carry no user)."""
    assert not [name for name, text in _en_services().items() if "administrator" not in text["description"]]
