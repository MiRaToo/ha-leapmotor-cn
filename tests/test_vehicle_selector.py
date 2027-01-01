"""多车 WebSocket 目标解析：配置条目数量优先于已加载条目。"""
import __future__
import ast
import asyncio
import importlib
import sys
import types
from pathlib import Path
from types import SimpleNamespace
import pytest


def _load_module():
    if "homeassistant" not in sys.modules:
        ha = types.ModuleType("homeassistant")
        ha.__path__ = []
        helpers = types.ModuleType("homeassistant.helpers")
        helpers.__path__ = []
        device_registry = types.ModuleType("homeassistant.helpers.device_registry")
        entity_registry = types.ModuleType("homeassistant.helpers.entity_registry")
        device_registry.async_get = lambda hass: hass.device_registry
        entity_registry.async_get = lambda hass: hass.entity_registry
        sys.modules.update({
            "homeassistant": ha,
            "homeassistant.helpers": helpers,
            "homeassistant.helpers.device_registry": device_registry,
            "homeassistant.helpers.entity_registry": entity_registry,
        })
    package = types.ModuleType("_vehicle_selector_test")
    package.__path__ = [str(Path(__file__).resolve().parents[1] / "custom_components" / "leapmotor")]
    const = types.ModuleType("_vehicle_selector_test.const")
    const.DOMAIN = "leapmotor"
    sys.modules[package.__name__] = package
    sys.modules[const.__name__] = const
    return importlib.import_module("_vehicle_selector_test.vehicle_selector")


mod = _load_module()


@pytest.fixture(autouse=True)
def scoped_registries(monkeypatch):
    def entries(registry, entry_id):
        return [item for item in registry.items if entry_id == getattr(item, "config_entry_id", None)
                or entry_id in getattr(item, "config_entries", ())]
    monkeypatch.setattr(mod.dr, "async_entries_for_config_entry", entries, raising=False)
    monkeypatch.setattr(mod.er, "async_entries_for_config_entry", entries, raising=False)


class Registry:
    def __init__(self, items=()):
        self.items = list(items)
        self.entities = {getattr(item, "entity_id", getattr(item, "id", "")): item for item in self.items}

    def async_get(self, key):
        return self.entities.get(key)


class Entries:
    def __init__(self, entries):
        self.entries = entries

    def async_entries(self, _domain):
        return self.entries


def setup(entries, loaded_ids=None):
    loaded_ids = set(loaded_ids if loaded_ids is not None else [entry.entry_id for entry in entries])
    coordinators = {
        entry.entry_id: SimpleNamespace(entry=entry, vin=entry.data["vin"])
        for entry in entries if entry.entry_id in loaded_ids
    }
    hass = SimpleNamespace(
        data={"leapmotor": coordinators}, config_entries=Entries(entries),
        device_registry=Registry(), entity_registry=Registry(),
    )
    return hass, coordinators


def entry(entry_id, vin):
    return SimpleNamespace(entry_id=entry_id, data={"vin": vin})


def test_websocket_resolves_once_and_reports_the_specific_selection_error():
    from test_charge_history_ws import Connection, extract, run

    hass, _ = setup([entry("a", "VIN-A"), entry("b", "VIN-B")], loaded_ids=["a"])
    calls = []

    def resolve(hass, msg):
        calls.append(msg)
        return mod.resolve_coordinator(hass, msg)

    handlers = extract(
        {"ws_list", "ws_charging_history", "ws_charging_official", "_recorder",
         "_coordinator", "_send_vehicle_error"},
        {"resolve_coordinator": resolve, "VehicleSelectionError": mod.VehicleSelectionError},
    )
    for handler, selector, code in (
        ("ws_list", {}, "vehicle_required"),
        ("ws_charging_history", {"entry_id": "a", "vin": "VIN-B"}, "vehicle_conflict"),
        ("ws_charging_official", {"vin": "VIN-B"}, "vehicle_unavailable"),
        ("ws_list", {"vin": "VIN-A"}, "not_found"),
    ):
        calls.clear()
        connection = Connection()
        msg = {"id": 42, **selector}
        run(handlers[handler](hass, connection, msg))
        assert calls == [msg]
        assert not connection.results
        error, = connection.errors
        assert error[:2] == (42, code)


def test_implicit_selection_keeps_single_vehicle_compatibility():
    only = entry("a", "VIN-A")
    hass, coordinators = setup([only])
    assert mod.resolve_coordinator(hass, {}) is coordinators["a"]


def test_unloaded_second_vehicle_still_requires_explicit_selection():
    a, b = entry("a", "VIN-A"), entry("b", "VIN-B")
    hass, _ = setup([a, b], loaded_ids=["a"])
    try:
        mod.resolve_coordinator(hass, {})
    except mod.VehicleSelectionError as err:
        assert str(err) == "vehicle_required"
    else:
        raise AssertionError("one loaded coordinator must not become a silent default")


def test_all_supplied_selectors_must_identify_the_same_vehicle():
    a, b = entry("a", "VIN-A"), entry("b", "VIN-B")
    hass, _ = setup([a, b])
    try:
        mod.resolve_coordinator(hass, {"entry_id": "a", "vin": "VIN-B"})
    except mod.VehicleSelectionError as err:
        assert str(err) == "vehicle_conflict"
    else:
        raise AssertionError("conflicting VIN and entry id must be rejected")


def test_device_and_entity_registry_select_the_configured_vin():
    a, b = entry("a", "VIN-A"), entry("b", "VIN-B")
    hass, coordinators = setup([a, b])
    hass.device_registry = Registry([SimpleNamespace(id="dev-b", identifiers={("leapmotor", "VIN-B")},
                                                     config_entries={"b"})])
    hass.entity_registry = Registry([SimpleNamespace(
        entity_id="sensor.vehicle_b_battery", platform="leapmotor", config_entry_id="b",
    )])
    assert mod.resolve_coordinator(hass, {"device_id": "dev-b"}) is coordinators["b"]
    assert mod.resolve_coordinator(hass, {"entity_id": "sensor.vehicle_b_battery"}) is coordinators["b"]


def test_explicit_but_unloaded_target_does_not_fall_back():
    a, b = entry("a", "VIN-A"), entry("b", "VIN-B")
    hass, _ = setup([a, b], loaded_ids=["a"])
    try:
        mod.resolve_coordinator(hass, {"vin": "VIN-B"})
    except mod.VehicleSelectionError as err:
        assert str(err) == "vehicle_unavailable"
    else:
        raise AssertionError("an explicit unavailable VIN must not resolve to another car")


def _vehicle_lists(hass):
    path = Path(mod.__file__).with_name("ws_api.py")
    tree = ast.parse(path.read_text(encoding="utf-8-sig"))
    functions = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                 and node.name in ("_configured_sync_vehicles", "ws_vehicles")]
    for node in functions:
        node.decorator_list = []
    namespace = vars(mod).copy()
    exec(compile(ast.Module(body=functions, type_ignores=[]), str(path), "exec",
                 flags=__future__.annotations.compiler_flag), namespace)
    result = {}
    connection = SimpleNamespace(send_result=lambda _, data: result.update(data))
    asyncio.run(namespace["ws_vehicles"](hass, connection, {"id": 1}))
    return result["vehicles"], namespace["_configured_sync_vehicles"](hass)


def test_identical_vins_never_mix_devices_or_trackers_between_entries():
    a, b = entry("a", "VIN-SAME"), entry("b", " vin-same ")
    hass, coordinators = setup([a, b])
    hass.device_registry = Registry([
        SimpleNamespace(id="wrong", identifiers={("leapmotor", "VIN-SAME")}, config_entry_id="other"),
        SimpleNamespace(id="dev-b", identifiers={("leapmotor", "VIN-SAME")}, config_entry_id="b"),
        SimpleNamespace(id="dev-a", identifiers={("leapmotor", "VIN-SAME")}, config_entry_id="a"),
    ])
    hass.entity_registry = Registry([
        SimpleNamespace(entity_id="device_tracker.crossed", config_entry_id="b",
                        platform="leapmotor", device_id="dev-a"),
        SimpleNamespace(entity_id="device_tracker.b", config_entry_id="b",
                        platform="leapmotor", device_id="dev-b"),
        SimpleNamespace(entity_id="device_tracker.a", config_entry_id="a",
                        platform="leapmotor", device_id="dev-a"),
    ])
    listed, archive = _vehicle_lists(hass)
    assert [(r["entry_id"], r["device_id"], r["tracker_entity_id"]) for r in listed] == [
        ("a", "dev-a", "device_tracker.a"), ("b", "dev-b", "device_tracker.b")]
    assert archive == []  # the per-VIN archive cannot identify a unique entry
    for key in ("a", "b"):
        assert mod.resolve_coordinator(hass, {"device_id": "dev-" + key}) is coordinators[key]
        assert mod.resolve_coordinator(hass, {"entity_id": "device_tracker." + key}) is coordinators[key]
    with pytest.raises(mod.VehicleSelectionError, match="vehicle_conflict"):
        mod.resolve_coordinator(hass, {"device_id": "dev-b", "entry_id": "a"})
    for request in ({"vin": "VIN-SAME"}, {"device_id": "wrong"}, {"entity_id": "device_tracker.crossed"}):
        with pytest.raises(mod.VehicleSelectionError, match="vehicle_unavailable"):
            mod.resolve_coordinator(hass, request)


def test_legacy_composite_device_needs_a_second_selector_with_matching_entry():
    a, b = entry("a", "VIN-SAME"), entry("b", "VIN-SAME")
    hass, coordinators = setup([a, b])
    hass.device_registry = Registry([SimpleNamespace(
        id="shared-id", identifiers={("leapmotor", "VIN-SAME")}, config_entries={"a", "b"},
    )])
    hass.entity_registry = Registry([
        SimpleNamespace(entity_id="device_tracker." + key, config_entry_id=key,
                        platform="leapmotor", device_id="shared-id") for key in ("b", "a")
    ])
    listed, archive = _vehicle_lists(hass)
    assert archive == []
    assert {row["entry_id"]: row["tracker_entity_id"] for row in listed} == {
        "a": "device_tracker.a", "b": "device_tracker.b"}
    with pytest.raises(mod.VehicleSelectionError, match="vehicle_unavailable"):
        mod.resolve_coordinator(hass, {"device_id": "shared-id"})
    with pytest.raises(mod.VehicleSelectionError, match="vehicle_conflict"):
        mod.resolve_coordinator(hass, {"entry_id": "b", "entity_id": "device_tracker.a"})
    assert mod.resolve_coordinator(hass, {"device_id": "shared-id", "entry_id": "a"}) is coordinators["a"]


def test_legacy_devices_and_stale_ownership_fail_closed_without_global_lookups():
    a = entry("a", "VIN-A")
    hass, coordinators = setup([a])
    device = SimpleNamespace(id="only", identifiers={("leapmotor", "VIN-A")}, config_entries={"a"})
    hass.device_registry = Registry([device])
    rows, archive = _vehicle_lists(hass)
    assert rows[0]["device_id"] == archive[0]["device_id"] == "only"
    coordinators["a"].vin = "OTHER"
    with pytest.raises(mod.VehicleSelectionError, match="vehicle_unavailable"):
        mod.resolve_coordinator(hass, {"device_id": "only"})
    coordinators["a"].vin = "VIN-A"
    duplicate = SimpleNamespace(id="other", identifiers=device.identifiers, config_entries={"a"})
    hass.device_registry = Registry([device, duplicate])
    rows, archive = _vehicle_lists(hass)
    assert rows[0]["device_id"] == "" and archive[0]["device_id"] is None
    with pytest.raises(mod.VehicleSelectionError, match="vehicle_unavailable"):
        mod.resolve_coordinator(hass, {"device_id": "only"})
