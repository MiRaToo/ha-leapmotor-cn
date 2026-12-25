"""Real coordinator scheduling with the offline HA fixtures and a simulated clock."""
import ast
import asyncio
import logging
from pathlib import Path
from unittest.mock import Mock
from types import MethodType, SimpleNamespace

import pytest

from test_config_flow_resend import FakeHass, _ConfigFlow, flow
from test_ha_waf_cooldown import runtime


def test_options_defaults_saved_values_and_invalid_charging(flow):
    entry = SimpleNamespace(entry_id="car", title="car", data={"vin": "VIN"}, options={})
    options = flow.mod.LeapmotorOptionsFlow(entry)
    options.hass = FakeHass()
    options.hass.config_entries.async_entries = lambda _: [entry]
    options.hass.config_entries.async_schedule_reload = lambda _: None
    for name in ("async_show_form", "async_create_entry", "async_abort"):
        setattr(options, name, MethodType(getattr(_ConfigFlow, name), options))

    def submit(data=None):
        return asyncio.run(options.async_step_init(data))

    defaults = submit()["data_schema"]({})
    assert defaults["poll_seconds"] == 60 and defaults["driving_poll_seconds"] == 6
    assert defaults["view_poll_seconds"] == 0 and defaults["charging_poll_seconds"] == 0
    saved = dict(poll_seconds=120, driving_poll_seconds=6,
                 view_poll_seconds=31, charging_poll_seconds=85)
    entry.options = saved.copy()
    assert saved.items() <= submit()["data_schema"]({}).items()
    assert saved.items() <= submit({})["data"].items()
    error = submit(dict(view_poll_seconds=42, charging_poll_seconds=19))
    assert error["errors"] == {"charging_poll_seconds": "invalid_charging_interval"}
    assert error["data_schema"]({})["view_poll_seconds"] == 42
    assert submit({"charging_poll_seconds": 0})["data"]["charging_poll_seconds"] == 0
    assert submit({"view_poll_seconds": 5})["errors"] == {"view_poll_seconds": "invalid_view_interval"}
    assert entry.options == saved


def state(*, driving=False, charging=False, unlocked=False):
    return SimpleNamespace(vehicle_state="driving" if driving else "parked",
                           charging=charging, locked=not unlocked, get=lambda _: None, flag=lambda _: False)


@pytest.mark.parametrize("mode", ["driving", "launch", "short_stop"])
@pytest.mark.parametrize("options, expected", [
    ({}, 6), ({"driving_poll_seconds": 15}, 15),
    ({"driving_poll_seconds": 37, "view_poll_seconds": 6}, 37),
])
def test_driving_cadence_ignores_foreground_interval(runtime, mode, options, expected):
    create, clock, _ = runtime
    c = create()
    c.entry.options = options
    c.state = state(driving=mode == "driving", unlocked=mode == "launch")
    if mode == "short_stop":
        c._short_stop_until = clock.now + 120
    assert c.app_view_seconds == expected and c._launch_boost_until == 0
    c._adapt_poll_interval()
    assert c.update_interval.total_seconds() == expected
    c.app_views = SimpleNamespace(active=True)
    c._adapt_poll_interval()
    assert c.update_interval.total_seconds() == c.app_view_seconds == expected
    if mode == "launch":
        clock.now += 601
        assert c.app_view_seconds == options.get("view_poll_seconds", expected)


@pytest.mark.parametrize("charging, park, charge, view, background, foreground", [
    (False, 60, 0, 15, 60, 15),
    (False, 90, 20, 130, 90, 90),
    (True, 90, 0, 30, 90, 30),
    (True, 90, 120, 50, 120, 50),
    (True, 90, 20, 60, 20, 20),
])
def test_charging_and_parked_front_and_background(runtime, charging, park, charge, view,
                                                background, foreground):
    create, clock, _ = runtime
    c = create()
    c.entry.options.update(poll_seconds=park, charging_poll_seconds=charge, view_poll_seconds=view)
    c.state = state(charging=charging, unlocked=charging)
    if charging:
        c._short_stop_until = clock.now + 90
    c._adapt_poll_interval()
    assert c.update_interval.total_seconds() == background
    assert c.app_view_seconds == foreground

    async def scenario():
        c.app_views.update("phone", "view")
        assert c.update_interval.total_seconds() == foreground
        c.app_views.update("phone", "view", leave=True)
        assert c.update_interval.total_seconds() == background
    asyncio.run(scenario())
    c._rate_limited_until = clock.now + 900
    assert c.app_view_seconds == max(120, 2 * background)


@pytest.mark.parametrize("options, parked, driving", [
    ({}, 60, 6),
    ({"driving_poll_seconds": 15}, 60, 15),
    ({"poll_seconds": 300, "driving_poll_seconds": 60}, 300, 60),
    ({"poll_seconds": 90, "driving_poll_seconds": 6}, 90, 6),
])
def test_legacy_migration_only_fills_missing_poll_intervals(options, parked, driving):
    path = Path(__file__).resolve().parents[1] / "custom_components/leapmotor/__init__.py"
    tree = ast.parse(path.read_text())
    tree.body = [n for n in tree.body if getattr(n, "name", "") == "async_migrate_entry"]
    scope = dict(__package__="server.leap", log=logging.getLogger(__name__),
                 HomeAssistant=object, ConfigEntry=object)
    exec(compile(tree, str(path), "exec"), scope)
    entry = SimpleNamespace(options={**options, "leapmore_ref": "keep"}, version=1)
    update = Mock()
    hass = SimpleNamespace(config_entries=SimpleNamespace(async_update_entry=update))
    assert asyncio.run(scope["async_migrate_entry"](hass, entry))
    saved = update.call_args.kwargs["options"]
    assert saved["poll_seconds"] == parked and saved["driving_poll_seconds"] == driving
    assert saved["leapmore_ref"] == "keep"
