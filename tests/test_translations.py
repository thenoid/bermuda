"""
translations/en.json covers what the code uses, and holds nothing for things that no longer exist.

The options flow is walked through Home Assistant's own flow manager, so the
step ids, form fields and description placeholders checked are the ones a
user really sees. Error codes, exception and issue keys are read from the
source (ast), entity translation keys from the entity classes, and services
from what the integration registers and from services.yaml.

Keys that are already unused upstream (before trilateration) are listed in
the ``UPSTREAM_*`` allow-lists below rather than removed, because the other
languages' files carry them too.
"""

from __future__ import annotations

import ast
import importlib
import inspect
import json
import re
from pathlib import Path

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import area_registry as ar
from homeassistant.util.yaml import load_yaml_dict
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.bermuda.config_flow import ROOM_AREA
from custom_components.bermuda.const import CONF_HISTORY_INFLUX_TOKEN
from custom_components.bermuda.const import DOMAIN
from custom_components.bermuda.const import HISTORY_BACKENDS
from custom_components.bermuda.const import PLATFORMS

PACKAGE = Path(__file__).parent.parent / "custom_components" / "bermuda"
EN = json.loads((PACKAGE / "translations" / "en.json").read_text(encoding="utf-8"))

# Unused before trilateration; kept because every language file carries them.
UPSTREAM_OPTION_ERRORS = {"some_active", "no_scanners", "no_devices"}  # init shows these as literal text
UPSTREAM_STEP_FIELDS = {("globalopts", "configured_devices")}  # the field moved to selectdevices
UPSTREAM_ENTITY_KEYS = {("sensor", "distance"), ("sensor", "area")}  # these sensors set their own names
PLACEHOLDER = re.compile(r"\{(\w+)\}")


async def _open_step(hass: HomeAssistant, entry: MockConfigEntry, step: str, *then: dict):
    manager = hass.config_entries.options
    result = await manager.async_init(entry.entry_id)
    assert result["type"] == FlowResultType.MENU
    result = await manager.async_configure(result["flow_id"], user_input={"next_step_id": step})
    for user_input in then:
        result = await manager.async_configure(result["flow_id"], user_input=user_input)
    return result


async def _walk_options_flow(hass: HomeAssistant, entry: MockConfigEntry) -> tuple[dict, list[dict]]:
    """The init menu, and one rendered form per step (plus variants that show extra fields)."""
    closet = ar.async_get(hass).async_create("Closet").id
    menu = await hass.config_entries.options.async_init(entry.entry_id)
    forms = []
    for step in menu["menu_options"]:
        forms.append(await _open_step(hass, entry, step))
    # Variants: editing one room, and the history form with a token saved (adds "remove the token").
    forms.append(await _open_step(hass, entry, "room_shapes", {ROOM_AREA: closet}))
    hass.config_entries.async_update_entry(entry, options={CONF_HISTORY_INFLUX_TOKEN: "not-a-real-token"})
    await hass.async_block_till_done()
    forms.append(await _open_step(hass, entry, "position_history"))
    for form in forms:
        assert form["type"] == FlowResultType.FORM, form
        hass.config_entries.options.async_abort(form["flow_id"])
    return menu, forms


def _source_trees():
    for path in sorted(PACKAGE.glob("*.py")):
        yield path.name, ast.parse(path.read_text(encoding="utf-8"))


def _string_constants(tree: ast.Module) -> dict[str, str]:
    """Module-level ``NAME = "text"`` (and ``NAME: Final = "text"``) assignments."""
    found = {}
    for node in tree.body:
        targets = (
            node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
        )
        value = getattr(node, "value", None)
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            found.update({target.id: value.value for target in targets if isinstance(target, ast.Name)})
    return found


def _resolve(node: ast.AST, tree: ast.Module, func: ast.AST | None, constants: dict[str, str]) -> set[str]:
    """The strings an expression can evaluate to: literals, constants, locals, parameters and ``a if c else b``."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, ast.IfExp):
        return _resolve(node.body, tree, func, constants) | _resolve(node.orelse, tree, func, constants)
    if not isinstance(node, ast.Name):
        return set()
    if func is not None:
        local = {
            sub.value
            for sub in ast.walk(func)
            if isinstance(sub, ast.Assign) and any(isinstance(t, ast.Name) and t.id == node.id for t in sub.targets)
        }
        if local:
            return set().union(*(_resolve(value, tree, func, constants) for value in local))
        params = [arg.arg for arg in func.args.args]
        if node.id in params:
            # A helper such as _validation_error(key): resolve its first argument at every call.
            index = params.index(node.id)
            values: set[str] = set()
            for caller in ast.walk(tree):
                if not isinstance(caller, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for call in ast.walk(caller):
                    if isinstance(call, ast.Call) and getattr(call.func, "id", None) == func.name:
                        if len(call.args) > index:
                            values |= _resolve(call.args[index], tree, caller, constants)
            return values
    return {constants[node.id]} if node.id in constants else set()


def _package_constants() -> dict[str, str]:
    """String constants of every module, so a constant imported from const.py resolves too."""
    constants: dict[str, str] = {}
    for _name, tree in _source_trees():
        constants |= _string_constants(tree)
    return constants


def _translation_keys_in_code() -> dict[str, set[str]]:
    """``translation_key=`` arguments in the source, by the en.json section they belong to."""
    sections: dict[str, set[str]] = {"exceptions": set(), "issues": set(), "selector": set()}
    package_constants = _package_constants()
    for _name, tree in _source_trees():
        constants = package_constants | _string_constants(tree)
        for func in ast.walk(tree):
            if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for call in ast.walk(func):
                if not isinstance(call, ast.Call):
                    continue
                for keyword in call.keywords:
                    if keyword.arg != "translation_key":
                        continue
                    callee = getattr(call.func, "attr", None) or getattr(call.func, "id", "")
                    section = {"async_create_issue": "issues", "SelectSelectorConfig": "selector"}.get(
                        callee, "exceptions"
                    )
                    keys = _resolve(keyword.value, tree, func, constants)
                    assert keys, f"could not resolve translation_key in {callee}() at line {call.lineno}"
                    sections[section] |= keys
    return sections


def _option_error_codes_in_code() -> set[str]:
    """Every error code the options flow can set: ``errors[...] = ...`` in config_flow, and the error modules' codes."""
    codes = set()
    package_constants = _package_constants()
    for name, tree in _source_trees():
        constants = package_constants | _string_constants(tree)
        if name in {"rooms.py", "history_influx.py"}:
            codes |= {value for key, value in _string_constants(tree).items() if key.startswith("ERROR_")}
        if name != "config_flow.py":
            continue
        for func in ast.walk(tree):
            if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(func):
                if isinstance(node, ast.Assign) and any(
                    isinstance(t, ast.Subscript) and getattr(t.value, "id", None) == "errors" for t in node.targets
                ):
                    codes |= _resolve(node.value, tree, func, constants)
    return codes


async def test_options_steps_fields_and_placeholders(hass: HomeAssistant, setup_bermuda_entry: MockConfigEntry):
    """Every step and form field has text, and every placeholder in a step's text is filled."""
    menu, forms = await _walk_options_flow(hass, setup_bermuda_entry)
    steps = EN["options"]["step"]
    seen_fields: dict[str, set[str]] = {"init": set()}
    for form in [menu, *forms]:
        step_id = form["step_id"]
        assert step_id in steps, f"options step {step_id!r} has no text in en.json"
        text = steps[step_id]
        assert text.get("title"), f"options step {step_id!r} has no title"
        is_form = form["type"] == FlowResultType.FORM
        fields = {str(key) for key in form["data_schema"].schema} if is_form and form.get("data_schema") else set()
        seen_fields.setdefault(step_id, set()).update(fields)
        missing = fields - set(text.get("data", {}))
        assert not missing, f"options step {step_id!r}: fields without a label: {sorted(missing)}"
        wanted = set(PLACEHOLDER.findall(text.get("title", "") + text.get("description", "")))
        given = set(form.get("description_placeholders") or {})
        assert wanted <= given, f"options step {step_id!r}: placeholders not filled: {sorted(wanted - given)}"
    assert set(menu["menu_options"]) <= set(steps)
    # No text for steps or fields that no longer exist.
    assert set(steps) == set(seen_fields), "en.json has options steps the flow never shows"
    for step_id, text in steps.items():
        for part in ("data", "data_description"):
            orphans = {f for f in text.get(part, {}) if (step_id, f) not in UPSTREAM_STEP_FIELDS}
            orphans -= seen_fields[step_id]
            assert not orphans, f"options step {step_id!r} {part} has text for unknown fields: {sorted(orphans)}"
    assert set(EN["config"]["step"]) == {"user"}


def test_options_errors_have_text_and_none_are_orphaned():
    """Every error code the options flow can show has text, and every error text is still used."""
    codes = _option_error_codes_in_code()
    # Codes that cannot be read from the source, because they are data: PolygonError.code, check.error.
    assert {"room_degenerate", "influx_rejected", "geo_anchor_incomplete", "room_floor_required"} <= codes
    errors = set(EN["options"]["error"])
    assert codes - errors == set(), "options errors without text in en.json"
    assert errors - codes - UPSTREAM_OPTION_ERRORS == set(), "en.json options errors that no code sets"
    assert "{influx_message}" in EN["options"]["error"]["influx_rejected"]


def test_exception_issue_and_selector_keys_match_the_code():
    """Service errors, repair issues and selector option labels: present for the code, nothing extra."""
    used = _translation_keys_in_code()
    assert used["exceptions"] == set(EN["exceptions"])
    assert used["issues"] == set(EN["issues"])
    assert used["selector"] == set(EN["selector"])
    for key in used["exceptions"]:
        assert EN["exceptions"][key].get("message"), key
    assert set(EN["selector"]["history_backend"]["options"]) == set(HISTORY_BACKENDS)


def _class_attr(cls: type, name: str):
    """A class's own ``_attr_<name>``; HA's entity metaclass moves it to ``__attr_<name>``."""
    value = vars(cls).get(f"__attr_{name}", vars(cls).get(f"_attr_{name}"))
    return None if isinstance(value, property) else value


def test_entity_translation_keys_have_names():
    """Each entity translation_key has a name, unless the class sets its own name; nothing else is listed."""
    used = set()
    for platform in map(str, PLATFORMS):  # the platforms the integration sets up
        module = importlib.import_module(f"custom_components.bermuda.{platform}")
        for _name, cls in inspect.getmembers(module, inspect.isclass):
            key = _class_attr(cls, "translation_key")
            if cls.__module__ != module.__name__ or key is None:
                continue
            if any(
                _class_attr(base, "name") is not None for base in cls.__mro__ if base.__module__.startswith("custom_")
            ):
                continue  # an explicit _attr_name wins over the translation
            used.add((platform, key))
            assert EN["entity"].get(platform, {}).get(key, {}).get("name"), f"{platform}.{key} has no name"
    assert {("sensor", "position"), ("sensor", "position_area"), ("device_tracker", "geo")} <= used
    listed = {(platform, key) for platform, keys in EN["entity"].items() for key in keys}
    assert listed - used - UPSTREAM_ENTITY_KEYS == set(), "en.json entity names that no entity uses"


async def test_services_match_services_yaml_and_en_json(hass: HomeAssistant, setup_bermuda_entry: MockConfigEntry):
    """The registered services, services.yaml and en.json list the same services and fields."""
    registered = set(hass.services.async_services().get(DOMAIN, {}))
    described = load_yaml_dict(str(PACKAGE / "services.yaml"))
    assert registered == set(described) == set(EN["services"])
    for service, spec in described.items():
        text = EN["services"][service]
        assert text.get("name") and text.get("description"), service
        fields = set((spec or {}).get("fields", {}))
        assert fields == set(text.get("fields", {})), service
        for field in fields:
            assert text["fields"][field].get("name"), f"{service}.{field}"
