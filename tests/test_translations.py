"""
translations/en.json covers what the code uses, and holds nothing for things that no longer exist.

Each check goes both ways (everything used has text, and every text is used):

- Options and config flow steps: both flows are walked through Home
  Assistant's own flow manager, so the step ids, form fields and description
  placeholders checked are the ones a user really sees. Every shown step has a
  title and a label for each field, every placeholder in its text is filled,
  and ``en.json`` has no step, ``data`` or ``data_description`` entry the flow
  never shows.
- Flow errors and aborts, read from the source (ast): in config_flow.py,
  ``errors[...] = ...`` and ``self._errors[...] = ...``, ``errors = {...}``
  dict literals (plain, annotated or ``|=``), ``errors.update(...)``,
  ``errors={...}`` keyword arguments, ``async_abort(reason=...)`` and the
  reasons HA's helpers abort with on their own (``already_configured`` from
  ``_abort_if_unique_id_configured``, ``already_in_progress`` from
  ``async_set_unique_id``), each counted for the config flow when inside
  the ConfigFlow class and for the options flow otherwise, plus the
  ``ERROR_*`` codes of rooms.py and history_influx.py (options flow).
- ``translation_key=`` arguments (exceptions, repair issues and selector
  option labels), read from the source.
- Entity translation keys of the set-up platforms: the class attribute
  ``_attr_translation_key`` and ``self._attr_translation_key = ...`` in the
  class's methods (eg ``__init__``). A key needs a name unless the class sets
  its own name.
- Services: what the integration registers, services.yaml and en.json list
  the same services and fields.

A test at the end runs the source scanners on a small made-up module, so a
form of key they are meant to find cannot silently stop being found.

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
import textwrap
from pathlib import Path
from unittest.mock import patch

from homeassistant import config_entries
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
# The config flow template's leftovers: the user step has no fields and sets no errors.
UPSTREAM_CONFIG_FIELDS = {("user", "username"), ("user", "password")}
UPSTREAM_CONFIG_ERRORS = {"auth"}
# Calibration 1 passes a sentence where HA expects an error code (errors={"err_scanner_no_record": "..."}),
# so there is no en.json key for it; the frontend shows a code it cannot translate as it is.
UPSTREAM_LITERAL_ERRORS = {"The selected scanner hasn't (yet) seen this device."}
PLACEHOLDER = re.compile(r"\{(\w+)\}")
# Home Assistant's own flow helpers that abort with a fixed reason, which the integration must translate.
IMPLICIT_ABORTS = {
    "_abort_if_unique_id_configured": {"already_configured"},
    "_async_abort_entries_match": {"already_configured"},
    "async_set_unique_id": {"already_in_progress"},  # another flow with the same unique id is running
}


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
    # The plan selector is only offered when NeonPlan has a plan to choose.
    with patch("custom_components.bermuda.neonplan_sync.async_list_plans", return_value=("ok", [("main", "Home")])):
        forms.append(await _open_step(hass, entry, "layout_source"))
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


def _is_errors_target(node: ast.AST) -> bool:
    """``errors`` or ``self._errors`` (the name HA's flow templates use)."""
    return (isinstance(node, ast.Name) and node.id == "errors") or (
        isinstance(node, ast.Attribute) and node.attr in {"errors", "_errors"}
    )


def _flow_functions(tree: ast.Module):
    """``(flow, function)`` for every function: "config" inside a ConfigFlow class, otherwise "options"."""
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            bases = {getattr(base, "attr", None) or getattr(base, "id", None) for base in node.bases}
            flow = "config" if "ConfigFlow" in bases else "options"
            for func in ast.walk(node):
                if isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    yield flow, func
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for func in ast.walk(node):
                if isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    yield "options", func


def _flow_codes_in_code(trees=None) -> dict[str, dict[str, set[str]]]:
    """
    Every error code and abort reason each flow can show, by flow ("config", "options") and kind ("error", "abort").

    Errors: ``errors[...] = ...`` (also ``self._errors``), ``errors = {...}``
    (also annotated, or ``|=``), ``errors.update(...)`` and ``errors={...}`` in
    config_flow.py, plus the error modules' ``ERROR_*`` codes. Aborts:
    ``async_abort(reason=...)`` in config_flow.py, and the fixed reasons of
    HA's helpers that abort on their own (``IMPLICIT_ABORTS``).
    """
    trees = list(_source_trees() if trees is None else trees)
    constants: dict[str, str] = {}
    for _name, tree in trees:
        constants |= _string_constants(tree)
    codes = {flow: {"error": set(), "abort": set()} for flow in ("config", "options")}
    for name, tree in trees:
        if name in {"rooms.py", "history_influx.py"}:
            codes["options"]["error"] |= {
                value for key, value in _string_constants(tree).items() if key.startswith("ERROR_")
            }
        if name != "config_flow.py":
            continue
        seen: set[int] = set()  # nested functions are walked twice
        for flow, func in _flow_functions(tree):
            for node in ast.walk(func):
                if id(node) in seen:
                    continue
                seen.add(id(node))
                values: list[ast.AST] = []
                kind = "error"
                if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                    # errors[...] = x, errors = {...}, errors: dict[str, str] = {...}, errors |= {...}
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    for target in targets:
                        if isinstance(target, ast.Subscript) and _is_errors_target(target.value):
                            values.append(node.value)
                        elif _is_errors_target(target) and isinstance(node.value, ast.Dict):
                            values.extend(node.value.values)
                elif isinstance(node, ast.Call):
                    method = getattr(node.func, "attr", None)
                    if method == "update" and _is_errors_target(node.func.value):
                        # errors.update({...}) and errors.update(key=code)
                        values.extend(v for arg in node.args if isinstance(arg, ast.Dict) for v in arg.values)
                        values.extend(keyword.value for keyword in node.keywords if keyword.arg is not None)
                    if method in IMPLICIT_ABORTS and not _disabled_by_keyword(node, method):
                        codes[flow]["abort"] |= IMPLICIT_ABORTS[method]
                    for keyword in node.keywords:
                        if keyword.arg == "errors" and isinstance(keyword.value, ast.Dict):
                            values.extend(keyword.value.values)
                        elif keyword.arg == "reason" and method == "async_abort":
                            kind = "abort"
                            values.append(keyword.value)
                for value in values:
                    codes[flow][kind] |= _resolve(value, tree, func, constants)
    return codes


def _disabled_by_keyword(call: ast.Call, method: str) -> bool:
    """``async_set_unique_id(..., raise_on_progress=False)`` never aborts."""
    if method != "async_set_unique_id":
        return False
    return any(
        keyword.arg == "raise_on_progress" and isinstance(keyword.value, ast.Constant) and keyword.value.value is False
        for keyword in call.keywords
    )


def _instance_attr_strings(tree: ast.Module, attr: str, constants: dict[str, str] | None = None) -> dict[str, set[str]]:
    """
    By class name: the strings ``self._attr_<attr> = ...`` assigns in the class's methods (eg ``__init__``).

    A class whose value cannot be resolved (eg an f-string) is listed with an empty set.
    """
    constants = (constants or {}) | _string_constants(tree)
    found: dict[str, set[str]] = {}
    for cls in tree.body:
        if not isinstance(cls, ast.ClassDef):
            continue
        for func in cls.body:
            if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(func):
                if not isinstance(node, ast.Assign):
                    continue
                for target in node.targets:
                    if (
                        isinstance(target, ast.Attribute)
                        and target.attr == f"_attr_{attr}"
                        and getattr(target.value, "id", None) == "self"
                    ):
                        found.setdefault(cls.name, set()).update(_resolve(node.value, tree, func, constants))
    return found


async def test_options_steps_fields_and_placeholders(hass: HomeAssistant, setup_bermuda_entry: MockConfigEntry):
    """Every step and form field has text, and every placeholder in a step's text is filled."""
    menu, forms = await _walk_options_flow(hass, setup_bermuda_entry)
    steps = EN["options"]["step"]
    seen_fields: dict[str, set[str]] = {"init": set()}
    for form in [menu, *forms]:
        _check_form("options", form, seen_fields)
    assert set(menu["menu_options"]) <= set(steps)
    _assert_no_orphan_steps("options", steps, seen_fields, UPSTREAM_STEP_FIELDS)


def _check_form(flow: str, form: dict, seen_fields: dict[str, set[str]]) -> None:
    """A shown step has a title, a label for each field and every placeholder filled; record its fields."""
    steps = EN[flow]["step"]
    step_id = form["step_id"]
    assert step_id in steps, f"{flow} step {step_id!r} has no text in en.json"
    text = steps[step_id]
    assert text.get("title"), f"{flow} step {step_id!r} has no title"
    is_form = form["type"] == FlowResultType.FORM  # a menu's data_schema is only next_step_id
    fields = {str(key) for key in form["data_schema"].schema} if is_form and form.get("data_schema") else set()
    seen_fields.setdefault(step_id, set()).update(fields)
    missing = fields - set(text.get("data", {}))
    assert not missing, f"{flow} step {step_id!r}: fields without a label: {sorted(missing)}"
    wanted = set(PLACEHOLDER.findall(text.get("title", "") + text.get("description", "")))
    given = set(form.get("description_placeholders") or {})
    assert wanted <= given, f"{flow} step {step_id!r}: placeholders not filled: {sorted(wanted - given)}"


def _assert_no_orphan_steps(flow: str, steps: dict, seen_fields: dict[str, set[str]], allowed: set) -> None:
    """No text for steps or fields that no longer exist."""
    assert set(steps) == set(seen_fields), f"en.json has {flow} steps the flow never shows"
    for step_id, text in steps.items():
        for part in ("data", "data_description"):
            orphans = {f for f in text.get(part, {}) if (step_id, f) not in allowed}
            orphans -= seen_fields[step_id]
            assert not orphans, f"{flow} step {step_id!r} {part} has text for unknown fields: {sorted(orphans)}"


async def test_config_flow_steps_errors_and_aborts(hass: HomeAssistant):
    """The config flow both ways: its steps, fields, placeholders, errors and abort reasons."""
    manager = hass.config_entries.flow
    form = await manager.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert form["type"] == FlowResultType.FORM, form
    seen_fields: dict[str, set[str]] = {}
    _check_form("config", form, seen_fields)
    manager.async_abort(form["flow_id"])
    _assert_no_orphan_steps("config", EN["config"]["step"], seen_fields, UPSTREAM_CONFIG_FIELDS)

    codes = _flow_codes_in_code()
    errors = set(EN["config"].get("error", {}))
    assert codes["config"]["error"] - errors == set(), "config errors without text in en.json"
    assert errors - codes["config"]["error"] - UPSTREAM_CONFIG_ERRORS == set(), "en.json config errors no code sets"
    assert codes["config"]["abort"] == set(EN["config"].get("abort", {}))
    assert codes["options"]["abort"] == set(EN["options"].get("abort", {}))

    # And a real abort: a second Bermuda entry is refused with a translated reason.
    MockConfigEntry(domain=DOMAIN).add_to_hass(hass)
    aborted = await manager.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert aborted["type"] == FlowResultType.ABORT
    assert aborted["reason"] in EN["config"]["abort"]


async def test_implicit_aborts_are_translated(hass: HomeAssistant):
    """A second Bluetooth discovery while the first is open aborts (already_in_progress) with text."""
    manager = hass.config_entries.flow
    context = {"source": config_entries.SOURCE_BLUETOOTH}
    first = await manager.async_init(DOMAIN, context=context, data=None)
    assert first["type"] == FlowResultType.FORM, first
    second = await manager.async_init(DOMAIN, context=context, data=None)
    assert second["type"] == FlowResultType.ABORT
    assert second["reason"] == "already_in_progress"
    assert EN["config"]["abort"][second["reason"]]
    manager.async_abort(first["flow_id"])


def test_options_errors_have_text_and_none_are_orphaned():
    """Every error code the options flow can show has text, and every error text is still used."""
    codes = _flow_codes_in_code()["options"]["error"]
    # Codes that cannot be read from the source, because they are data: PolygonError.code, check.error.
    assert {"room_degenerate", "influx_rejected", "geo_anchor_incomplete", "room_floor_required"} <= codes
    assert UPSTREAM_LITERAL_ERRORS <= codes, "the errors={...} literal in calibration1_global was not found"
    errors = set(EN["options"]["error"])
    assert codes - errors - UPSTREAM_LITERAL_ERRORS == set(), "options errors without text in en.json"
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
    instance_keys: dict[str, set[str]] = {}
    instance_names: dict[str, set[str]] = {}
    constants = _package_constants()
    for filename, tree in _source_trees():
        module_name = f"custom_components.bermuda.{filename.removesuffix('.py')}"
        for cls, keys in _instance_attr_strings(tree, "translation_key", constants).items():
            assert keys, f"could not resolve self._attr_translation_key in {filename} {cls}"
            instance_keys[f"{module_name}.{cls}"] = keys
        for cls, names in _instance_attr_strings(tree, "name", constants).items():
            instance_names[f"{module_name}.{cls}"] = names

    def sets_own_name(cls: type) -> bool:
        return any(
            _class_attr(base, "name") is not None or f"{base.__module__}.{base.__name__}" in instance_names
            for base in cls.__mro__
            if base.__module__.startswith("custom_")
        )

    for platform in map(str, PLATFORMS):  # the platforms the integration sets up
        module = importlib.import_module(f"custom_components.bermuda.{platform}")
        for _name, cls in inspect.getmembers(module, inspect.isclass):
            if cls.__module__ != module.__name__:
                continue
            keys = set(instance_keys.get(f"{cls.__module__}.{cls.__name__}", set()))
            if (key := _class_attr(cls, "translation_key")) is not None:
                keys.add(key)
            if not keys or sets_own_name(cls):
                continue  # no key, or an explicit name wins over the translation
            for key in keys:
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


def test_the_source_scanners_find_every_form_they_look_for():
    """The ast scanners above, run on a made-up module that uses each form once."""
    tree = ast.parse(
        textwrap.dedent(
            """
            MADE_UP_CODE = "from_a_constant"

            class Flow(config_entries.ConfigFlow, domain="x"):
                async def async_step_user(self, user_input=None):
                    self._errors["base"] = "config_subscript"
                    errors: dict[str, str] = {"base": "annotated_dict"}
                    errors.update({"a": "update_dict"}, b="update_keyword")
                    errors |= {"c": "augmented_dict"}
                    await self.async_set_unique_id("x")
                    self._abort_if_unique_id_configured()
                    return self.async_abort(reason="config_abort")

            class Options(OptionsFlowWithConfigEntry):
                async def async_step_init(self, user_input=None):
                    errors = {"base": "dict_assignment"}
                    errors["field"] = MADE_UP_CODE
                    await self.async_set_unique_id("x", raise_on_progress=False)
                    if user_input:
                        return self.async_abort(reason="options_abort")
                    return self.async_show_form(step_id="init", errors={"other": "dict_keyword"})

            class Sensor(BermudaEntity):
                _attr_translation_key = "class_key"

                def __init__(self, kind):
                    self._attr_translation_key = "instance_key" if kind else "other_instance_key"
            """
        )
    )
    assert _flow_codes_in_code([("config_flow.py", tree)]) == {
        "config": {
            "error": {"config_subscript", "annotated_dict", "update_dict", "update_keyword", "augmented_dict"},
            "abort": {"config_abort", "already_configured", "already_in_progress"},
        },
        "options": {"error": {"dict_assignment", "from_a_constant", "dict_keyword"}, "abort": {"options_abort"}},
    }
    assert _instance_attr_strings(tree, "translation_key") == {"Sensor": {"instance_key", "other_instance_key"}}
