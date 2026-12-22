"""Local HA smoke test. Run with an isolated Home Assistant environment.

    python tools/check_app_ha.py

Tested with HA 2026.12.2 on Python 3.14 and HA 2024.11.0 on Python 3.12.
The 2024 test environment needs josepy<2 and pycares<5 for HA dependencies.

The test binds 127.0.0.1:18123 only, creates a temporary HA configuration and
two temporary users, and uses the offline vehicle simulator. No installation,
existing HA configuration, account, vehicle, SMS or user credential is needed.

For the actual app browser test, use --serve --origin http://127.0.0.1:5200
--credentials /path/to/a/new/private/file. Credentials are never printed.
In foreground mode SIGUSR1 removes location and control, SIGUSR2 revokes all
paired devices, and SIGTERM or SIGINT stops this temporary instance.
SIGHUP toggles a synthetic HTTP 500 for vehicle-list reads only. With
--control-edits, SIGUSR1 and SIGUSR2 disable and restore one phone's
remote control grant without changing its pairing.
With --view-edits the same signals change only location and media.
With --stale-report the vehicle repeats the same old report until SIGURG.
The collection and receipt timestamps continue to advance.
Add --lan or --lan-history to exercise an encrypted LAN invitation over
the same isolated loopback server. These modes never export an HA token.
Use --serve --lan --lan-bluetooth to include read-only Bluetooth status
alongside control, mileage and location on the synthetic car with lock right 110.
"""
from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import os
from pathlib import Path
import re
import signal
import socket
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory
import time
from types import MappingProxyType
from unittest.mock import patch
from uuid import uuid4
from zoneinfo import ZoneInfo

import aiohttp
from homeassistant import auth, bootstrap, config_entries, const, core, loader
from homeassistant.auth.const import GROUP_ID_ADMIN, GROUP_ID_USER
from homeassistant.components import websocket_api
from homeassistant.components.http import ApiConfig, HomeAssistantHTTP
from homeassistant.components.http import const as http_const

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from custom_components import leapmotor
from custom_components.leapmotor import app_ha, config_flow
from custom_components.leapmotor.api import EP_VEHICLE_LIST
from custom_components.leapmotor.app_models import now_ms
from custom_components.leapmotor.const import CONF_LAUNCH_BOOST, CONF_POLL_SECONDS, CONF_SHORT_STOP_SECONDS
from custom_components.leapmotor.coordinator import LeapmotorCoordinator
from custom_components.leapmotor.sync_archive import SyncArchive
from custom_components.leapmotor.trips import TripRecorder
from server.simulation import FakeClient, SAMPLE_PIN, SAMPLE_VIN, sample_frame

HOST, PORT = "127.0.0.1", 18123
BASE = f"http://{HOST}:{PORT}"


class LocalClient(FakeClient):
    list_unavailable = False
    previous_report = None

    def get_car_state(self, vin):
        if self.previous_report is not None:
            return sample_frame(vin, step=8, extra={"sts": self.previous_report})
        return super().get_car_state(vin)

    def global_call(self, path):
        assert path == EP_VEHICLE_LIST
        if self.list_unavailable:
            return {"_status": 500, "_raw": "simulated error"}
        cars = [{**v.raw, "vin": v.vin, "carType": v.car_type, "carId": v.car_id,
                 "nickName": v.nick_name, "seriesName": v.series_name} for v in self.vehicles]
        return {"code": 0, "data": {"sharedcars": cars}}


def local_only(event, args):
    if event in ("socket.bind", "socket.connect") and args[0].family in (socket.AF_INET, socket.AF_INET6):
        if args[1][0] != HOST:
            raise RuntimeError("The HA smoke test only permits loopback")


async def access(hass, admin):
    group = GROUP_ID_ADMIN if admin else GROUP_ID_USER
    user = await hass.auth.async_create_user("test", group_ids=[group])
    refresh = await hass.auth.async_create_refresh_token(user, client_id=BASE)
    return hass.auth.async_create_access_token(refresh, HOST)


async def session(client, token):
    ws = await client.ws_connect(BASE + "/api/websocket")
    assert (await ws.receive_json())["type"] == "auth_required"
    await ws.send_json({"type": "auth", "access_token": token})
    assert (await ws.receive_json())["type"] == "auth_ok"
    return ws


def test_entry(unique_id):
    kwargs = {"subentries_data": ()} if "subentries_data" in inspect.signature(
        config_entries.ConfigEntry).parameters else {}
    return config_entries.ConfigEntry(
        domain="leapmotor", data={"vin": SAMPLE_VIN, "account_id": "simulation", "car_type": "C10"},
        discovery_keys=MappingProxyType({}), options={}, title="Test vehicle", version=4, minor_version=1,
        source="user", unique_id=unique_id, **kwargs)


def test_device(hass, entry):
    from homeassistant.helpers import device_registry as dr, entity_registry as er
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("leapmotor", SAMPLE_VIN)}, name="Simulated C10")
    tracker = er.async_get(hass).async_get_or_create(
        "device_tracker", "leapmotor", entry.unique_id + "_tracker", config_entry=entry, device_id=device.id,
        suggested_object_id="leapmotor_" + entry.unique_id)
    return device.id, tracker.entity_id


async def exercise(hass, entry, client):
    manager = hass.data[app_ha.MANAGER]
    registered = set(hass.data[websocket_api.DOMAIN])
    await app_ha.async_register(hass)
    assert set(hass.data[websocket_api.DOMAIN]) == registered
    assert app_ha.PREFIX + "state" in registered
    assert "leapmotor/sync/v1/info" in registered
    code = await enable_phone(hass, entry, defaults_only=True)
    await verify_phone(hass, entry, client, manager, code)


async def enable_phone(hass, entry, *, history_only=False, media=False, defaults_only=False):
    """Exercise the actual HA options flow and issue one short-lived code."""
    options = config_flow.LeapmotorOptionsFlow(entry)
    options.hass = hass
    form = await options.async_step_init()
    assert form["step_id"] == "init"
    if not entry.options:
        defaults = form["data_schema"]({})
        assert not defaults[app_ha.ENABLED]
        assert set(defaults[app_ha.SCOPES_KEY]) == app_ha.SCOPES - {"state"}
    settings = {app_ha.ENABLED: True, app_ha.PAIR: True, app_ha.SCOPES_KEY: ["control", "mileage", "location"]}
    if defaults_only:
        # Use the same unedited defaults a first-time HA user sees.
        assert not entry.options and not history_only and not media
        del settings[app_ha.SCOPES_KEY]
    if media:
        settings[app_ha.SCOPES_KEY] = ["media"]
    if history_only:
        settings[app_ha.PAIR_HISTORY_ONLY] = True
        invalid = form["data_schema"]({**settings, app_ha.SCOPES_KEY: ["control"]})
        retry = await options.async_step_init(invalid)
        assert retry["errors"][app_ha.SCOPES_KEY] == "leapmore_mileage_required"
        assert retry["data_schema"]({})[app_ha.PAIR_HISTORY_ONLY] is True
    values = form["data_schema"](settings)
    if defaults_only:
        assert set(values[app_ha.SCOPES_KEY]) == app_ha.SCOPES - {"state"}
    assert values[app_ha.PAIR_HISTORY_ONLY] is history_only
    pair_form = await options.async_step_init(values)
    assert pair_form["step_id"] == ("leapmore_history_pair" if history_only else "leapmore_pair")
    code = pair_form["description_placeholders"]["code"]
    # On older HA, options request a reload immediately. Keep the injected
    # offline coordinator instead of replacing it with a fresh cloud client.
    with patch.object(config_entries.ConfigEntries, "async_schedule_reload"):
        saved = await getattr(options, "async_step_" + pair_form["step_id"])({})
    assert "code" not in saved["data"] and code not in str(saved["data"])
    assert app_ha.PAIR_HISTORY_ONLY not in saved["data"] and app_ha.PAIR not in saved["data"]
    hass.config_entries.async_update_entry(entry, options=saved["data"])
    return code


async def verify_foreground(c, rpc, ws, basic, token, records_token):
    """Measure the actual HA scheduler, with no intervening phone requests."""
    view = str(uuid4())
    active = {**basic, "view_id": view}
    assert c.update_interval.total_seconds() == 60
    await rpc(ws, "state", active, records_token, "forbidden")
    assert not c.app_views.active and c.update_interval.total_seconds() == 60
    updates = asyncio.Queue()
    loop = asyncio.get_running_loop()
    remove = c.async_add_listener(lambda: updates.put_nowait((loop.time(), c.app_received_at)))
    try:
        initial = await rpc(ws, "state", active, token)
        assert c.app_views.active and c.update_interval.total_seconds() == 6
        assert updates.empty()
        previous = loop.time()
        received = initial["receivedAt"]
        intervals = []
        for _ in range(2):
            tick, stamp = await asyncio.wait_for(updates.get(), 9)
            intervals.append(round(tick - previous, 2))
            # HA aligns each scheduled refresh to a per-coordinator offset.
            assert 4.5 < tick - previous < 9 and stamp > received, intervals
            previous, received = tick, stamp
        assert await rpc(ws, "state", {**basic, "end_view": view}, token) == {"ended": True}
        assert not c.app_views.active and c.update_interval.total_seconds() == 60
        await asyncio.sleep(7.25)
        assert updates.empty() and c.app_received_at == received
        print(f"PASS parked HA polls 60s -> 6s -> 60s, observed {intervals}s, fast timer cancelled", flush=True)
    finally:
        remove()
        c.app_views.close()


async def verify_quick_read(c, rpc, ws, basic, token):
    """Force overlap with HA's regular poll and hold an unrelated slow service."""
    started, release, slow, finish = (asyncio.Event() for _ in range(4))
    collect = c._collect

    async def held_poll():
        started.set()
        await release.wait()
        return await collect()

    async def held_extras():
        slow.set()
        await finish.wait()

    with (patch.object(c, "light_first_refresh", False),
          patch.object(c, "_last_heavy", 0.0),
          patch.object(c, "_refresh_heavy", held_extras),
          patch.object(c, "_photo_due", return_value=False)):
        before = c.app_received_at
        fresh = await asyncio.wait_for(rpc(ws, "state", {**basic, "refresh": True}, token), 2)
        assert fresh["receivedAt"] >= before and c._last_heavy == 0 and not slow.is_set()
        with patch.object(c, "_collect", side_effect=held_poll) as calls:
            scheduled = asyncio.create_task(c.async_refresh())
            try:
                await asyncio.wait_for(started.wait(), 2)
                assert c.app_frame_in_flight
                reader = asyncio.create_task(rpc(ws, "state", {**basic, "refresh": True}, token))
                await asyncio.sleep(.12)
                assert not reader.done()
                release.set()
                await asyncio.wait_for(slow.wait(), 2)
                shared = await asyncio.wait_for(reader, 2)
                assert shared["receivedAt"] > fresh["receivedAt"] and calls.call_count == 1
                assert not scheduled.done() and not c.app_frame_in_flight
            finally:
                release.set()
                finish.set()
                await scheduled
    print("PASS quick frame read, joined one HA poll, no waiting for energy or photos", flush=True)


async def verify_phone(hass, entry, client, manager, code):
    admin, user = await access(hass, True), await access(hass, False)
    ident = 0

    async def rpc(ws, op, params, device="", error=None):
        nonlocal ident
        ident += 1
        await ws.send_json({"type": app_ha.PREFIX + op, "id": ident,
                            "params": params, "device_token": device})
        message = await ws.receive_json(timeout=10)
        assert message["id"] == ident
        assert message["success"] == (error is None), (op, message.get("error", {}).get("code"))
        if error:
            assert message["error"]["code"] == error, (op, message["error"]["code"])
            return None
        return message["result"]

    pair = {"device_id": str(uuid4()), "label": "Simulated phone", "code": code}
    native = BASE + "/api/leapmotor/app/v1/"
    async with aiohttp.ClientSession() as http:
        unauthorized = await http.post(native + "state", json={})
        assert unauthorized.status == 401
        ws = await session(http, user)
        await rpc(ws, "pair", pair, error="unauthorized")
        await ws.close()
        ws = await session(http, admin)
        await rpc(ws, "vehicles", {}, "unpaired", "unauthorized")
        ident += 1
        await ws.send_json({"type": "leapmotor/sync/v1/info", "id": ident})
        legacy = await ws.receive_json(timeout=10)
        assert legacy["success"] and legacy["result"]["protocol_version"] == 1
        access_info = await rpc(ws, "pair", pair)
        await rpc(ws, "pair", pair, error="unauthorized")
        token = access_info["token"]
        assert (await rpc(ws, "info", {}, token))["protocol_version"] == 1
        cars = await rpc(ws, "vehicles", {}, token)
        assert len(cars) == 1 and cars[0]["vin"] == SAMPLE_VIN
        assert all(cars[0]["grants"][name] for name in ("mileage", "location", "control"))
        assert all(cars[0]["backendAccess"][name] for name in ("media", "bluetoothStatus"))
        assert not cars[0]["backendAccess"]["historyOnly"] and not client.sent
        print("PASS first HA pairing with untouched defaults, location, mileage, control, media and BLE", flush=True)
        assert cars[0]["recording"] == {
            "enabled": True, "collecting": None, "archiveReady": True,
            "lastSampleAt": None, "gapCount": None, "problem": None}

        async def legacy_vehicles(op):
            nonlocal ident
            ident += 1
            await ws.send_json({"type": "leapmotor/" + op, "id": ident})
            answer = await ws.receive_json(timeout=10)
            assert answer["id"] == ident and answer["success"]
            return answer["result"]["vehicles"]

        primary = test_device(hass, entry)
        single = await legacy_vehicles("sync/v1/vehicles")
        assert single[0]["device_id"] == primary[0] and single[0]["entry_id"] == entry.entry_id
        duplicate = test_entry("duplicate")
        hass.config_entries._entries[duplicate.entry_id] = duplicate
        try:
            other = test_device(hass, duplicate)
            listed = await legacy_vehicles("vehicles/list")
            assert {row["entry_id"]: (row["device_id"], row["tracker_entity_id"]) for row in listed} == {
                entry.entry_id: primary, duplicate.entry_id: other}
            ambiguous = await legacy_vehicles("sync/v1/vehicles")
            assert ambiguous[0]["entry_id"] is None and ambiguous[0]["device_id"] is None
            await rpc(ws, "vehicles", {}, token, "unauthorized")
        finally:
            del hass.config_entries._entries[duplicate.entry_id]
        basic = {"vehicle_ref": cars[0]["id"]}
        assert await rpc(ws, "devices/access", basic, token) == {"vehicleId": cars[0]["id"], "control": True}
        diagnostic = await rpc(ws, "diagnostics/summary", basic, token)
        assert diagnostic["check"] == "ok" and diagnostic["polling"]["intervalSeconds"]
        assert "bluetooth" in diagnostic and SAMPLE_VIN not in json.dumps(diagnostic)
        client.list_unavailable = True
        try:
            await rpc(ws, "vehicles", {}, token, "upstream_unavailable")
            await rpc(ws, "state", basic, token, "upstream_unavailable")
            assert (await rpc(ws, "devices/access", basic, token))["control"]
        finally:
            client.list_unavailable = False
        state = await rpc(ws, "state", basic, token)
        assert state["soc"] == 70 and state["batteryMinTempC"] == 20
        archive = await rpc(ws, "history/v1/vehicles", basic, token)
        assert archive["source_id"] == legacy["result"]["source_id"]
        assert archive["dataset_id"] == legacy["result"]["dataset_id"]
        assert [car["vin"] for car in archive["vehicles"]] == [SAMPLE_VIN]
        info = await rpc(ws, "history/v1/info", {**basic, "omit_location": True}, token)
        assert info["supports_omit_location"] and info["membership_batch_size"] == 32
        assert "archive_page_limit" not in legacy["result"]
        scope = {**basic, "vehicle_id": archive["vehicles"][0]["vehicle_id"], "omit_location": True}
        initial = await rpc(ws, "history/v1/bootstrap", {**scope, "limit": info["archive_page_limit"]}, token)
        samples = [row["data"] for row in initial["items"] if row["entity_type"] == "observation"]
        assert len(samples) == 1 and not set(samples[0]["signals_raw"]).intersection({"2", "3", "latitude", "longitude"})
        records = [row["data"] for row in initial["items"] if row["entity_type"] == "record"]
        assert len(records) == 1 and records[0]["phase"] == "recording"
        record = {k: records[0][k] for k in ("record_id", "kind", "membership_revision")}
        batch = await rpc(ws, "history/v2/memberships", {**scope, "records": [record]}, token)
        assert batch["pages"][0]["observation_ids"] == [samples[0]["observation_id"]]
        assert batch["pages"][0]["source_id"] == legacy["result"]["source_id"]
        assert batch["pages"][0]["protocol_version"] == 2
        ledger = {**basic, "vin": SAMPLE_VIN}
        trip = {**ledger, "trip_id": record["record_id"]}
        active = await rpc(ws, "history/trips/list", {**ledger, "omit_location": True}, token)
        assert active["can_end_trip"] and active["active"]["points"][0][:3] == [None, None, 42]
        records_phone = {"device_id": str(uuid4()), "label": "Ledger",
                         "code": await enable_phone(hass, entry, history_only=True)}
        await rpc(ws, "pair", records_phone, error="history_only")
        assert len(manager.devices(entry.entry_id)) == 1
        records_phone["purpose"] = "history"
        records_token = (await rpc(ws, "pair", records_phone))["token"]
        await rpc(ws, "pair", records_phone, error="unauthorized")
        assert (await rpc(ws, "info", {}, records_token))["protocol_version"] == 1
        assert not (await rpc(ws, "vehicles", {}, records_token))[0]["grants"]["control"]
        assert not (await rpc(ws, "vehicles", {}, records_token))[0]["grants"]["location"]
        before_grants = manager.devices(entry.entry_id)
        had_media = (await rpc(ws, "vehicles", {}, token))[0]["backendAccess"]["media"]
        await edit_device(entry, admin, {"location": False})
        hidden = await rpc(ws, "state", basic, token)
        assert hidden["latitude"] is hidden["longitude"] is None and hidden["controlAllowed"]
        await edit_device(entry, admin, {"location": True, "media": True})
        upgraded, = await rpc(ws, "vehicles", {}, token)
        assert upgraded["grants"]["location"] and upgraded["backendAccess"]["media"]
        assert upgraded["grants"]["control"] and upgraded["grants"]["mileage"]
        assert (await rpc(ws, "state", basic, token))["latitude"] is not None
        history, = await rpc(ws, "vehicles", {}, records_token)
        assert not history["grants"]["location"] and not history["backendAccess"]["media"]
        await edit_device(entry, admin, {"media": False})
        assert not (await rpc(ws, "vehicles", {}, token))[0]["backendAccess"]["media"]
        if had_media:
            await edit_device(entry, admin, {"media": True})
        assert before_grants == manager.devices(entry.entry_id) and not client.sent
        print("PASS full vehicle defaults, location and media edits on same registration, history isolated", flush=True)
        await rpc(ws, "devices/access", basic, records_token, "forbidden")
        limited = await rpc(ws, "diagnostics/summary", basic, records_token)
        assert limited["historyOnly"] and "recording" in limited
        assert "polling" not in limited and "bluetooth" not in limited
        print("PASS full and history-only HA diagnostic projections", flush=True)
        assert not (await rpc(ws, "history/trips/list", ledger, records_token))["can_end_trip"]
        await rpc(ws, "state", basic, records_token, "forbidden")
        await rpc(ws, "plans/charge", basic, records_token, "forbidden")
        assert (await rpc(ws, "plans/charge", basic, token))["percent"] == 90
        await rpc(ws, "history/trips/end", trip, records_token, "forbidden")
        await rpc(ws, "history/trips/track", {**trip, "omit_location": True}, token, "forbidden")
        assert (await rpc(ws, "history/trips/track", trip, token))["points"][0][0] is not None
        assert (await rpc(ws, "history/trips/end", trip, token))["ended"]
        await rpc(ws, "history/trips/end", trip, token, "conflict")
        completed = await rpc(ws, "history/trips/list", ledger, token)
        assert completed["active"] is None and completed["trips"][0]["manually_ended"]
        saved = TripRecorder(hass, SAMPLE_VIN)
        await saved.async_load()
        assert len(await saved.track(trip["trip_id"])) == 1
        changes = await rpc(ws, "history/v1/pull", {**scope, "cursor": initial["cursor"]}, token)
        assert [row["data"]["phase"] for row in changes["changes"] if row["op"] == "record.upsert"] == ["completed"]
        temperatures = await rpc(ws, "history/temperature", {
            **basic, "vin": SAMPLE_VIN, "from_ms": state["receivedAt"], "to_ms": state["receivedAt"] + 1}, token)
        assert temperatures["points"] == [[state["receivedAt"], 20]]
        c = hass.data["leapmotor"][entry.entry_id]
        # One manually refreshed copy of the same report cannot prove a new sample.
        await rpc(ws, "state", {**basic, "refresh": True}, token)
        assert (await rpc(ws, "vehicles", {}, records_token))[0]["recording"] == cars[0]["recording"]
        # Exclude automatic short-stop and departure boosts from the parked-view measurement.
        hass.config_entries.async_update_entry(entry, options={
            **entry.options, CONF_POLL_SECONDS: 60, CONF_SHORT_STOP_SECONDS: 0, CONF_LAUNCH_BOOST: False})
        remove_listener = c.async_add_listener(lambda: None)
        try:
            client.frames[SAMPLE_VIN] = sample_frame()
            next_frame = await rpc(ws, "state", {**basic, "refresh": True}, token)
            status = (await rpc(ws, "vehicles", {}, records_token))[0]["recording"]
            assert status["collecting"] and status["lastSampleAt"] == next_frame["receivedAt"]
            await rpc(ws, "state", {**basic, "refresh": True}, token)
            assert (await rpc(ws, "vehicles", {}, token))[0]["recording"] == status
        finally:
            remove_listener()
        await verify_foreground(c, rpc, ws, basic, token, records_token)
        await verify_quick_read(c, rpc, ws, basic, token)
        assert (await rpc(ws, "vehicles", {}, token))[0]["recording"]["collecting"] is None
        hass.config_entries.async_update_entry(entry, pref_disable_polling=True)
        stopped = (await rpc(ws, "vehicles", {}, token))[0]["recording"]
        assert stopped["enabled"] is stopped["collecting"] is False
        hass.config_entries.async_update_entry(entry, pref_disable_polling=False)
        client.frames.clear()
        assert (await rpc(ws, "state", {**basic, "refresh": True}, token))["speedKmh"] == 0
        params = {**basic, "vin": SAMPLE_VIN, "request_id": str(uuid4()),
                  "pin": SAMPLE_PIN, "command": {"kind": "lock", "locked": False},
                  "expires_at": now_ms() + 60_000}
        receipt = await rpc(ws, "control/submit", params, token)
        assert receipt["msgId"] == params["request_id"]
        assert await rpc(ws, "control/status", {**basic, "request_id": receipt["msgId"]}, token) == "confirmed"

        async def post(op, params, auth_token=admin, status=200, device=token):
            response = await http.post(native + op, headers={"Authorization": "Bearer " + auth_token},
                                       json={"params": params, "device_token": device})
            assert response.status == status, (op, response.status)
            return (await response.json()).get("result")

        await post("vehicles", {}, user, 403)
        await post("state", basic, device=records_token, status=403)
        await post("control/submit", params, device=records_token, status=403)
        await rpc(ws, "devices/revoke", {"device_id": records_phone["device_id"]}, records_token)
        await rpc(ws, "history/trips/list", ledger, records_token, "unauthorized")
        assert await post("vehicles", {}) == await rpc(ws, "vehicles", {}, token)
        assert (await post("control/submit", params))["msgId"] == params["request_id"]
        assert len(client.sent) == 1
        assert (await post("state", {**basic, "refresh": True}))["locked"] is False
        client.vehicles[0].raw["rightList"] = "110"
        client.frames[SAMPLE_VIN] = sample_frame(charging=True)
        frame = await post("state", {**basic, "refresh": True})
        assert frame["charging"] == "charging" and frame["controlAllowed"] and frame["mileageAllowed"]
        await rpc(ws, "plans/charge", basic, token, "forbidden")
        await rpc(ws, "control/submit", {**params, "request_id": str(uuid4()),
                  "command": {"kind": "charge", "plan": {"limit": 80}}}, token, "forbidden")
        assert (await rpc(ws, "history/v1/vehicles", basic, token))["vehicles"][0]["vin"] == SAMPLE_VIN
        client.vehicles[0].raw["moduleRights"] = ""
        assert "recording" not in (await post("vehicles", {}))[0]
        frame = await post("state", basic)
        assert frame["locationAllowed"] is frame["mileageAllowed"] is frame["controlAllowed"] is False
        assert frame["latitude"] is frame["longitude"] is frame["odometer"] is None
        await post("control/submit", params, status=403)
        await rpc(ws, "history/v1/vehicles", basic, token, "forbidden")
        assert len(client.sent) == 1
        await post("history/v1/vehicles", basic, status=404)
        await rpc(ws, "devices/revoke", {"device_id": pair["device_id"]}, token)
        await rpc(ws, "state", basic, token, "unauthorized")
        await post("state", basic, status=401)
        await ws.close()
        assert not manager.devices(entry.entry_id)
    print("PASS HA", const.__version__, "admin and device checks, options, pair, state, history, "
          "mock submit, query, HTTP, replay, revoke")


async def prepare_browser(hass, http, origin, c):
    """Install only the normal, authenticated states view and seed an offline drive."""
    from aiohttp import web
    from homeassistant.components.api import APIStatesView
    from custom_components.leapmotor.charge_history import ChargeHistoryIndex
    from custom_components.leapmotor.charging import ChargeRecorder
    from custom_components.leapmotor.energy_daily import DailyEnergyV1Store, EnergyDayStore
    from server.simulation import demo_drive

    @web.middleware
    async def loopback_only(request, handler):
        if (request.remote != HOST or request.host != f"{HOST}:{PORT}"
                or any(value not in (BASE, origin) for value in request.headers.getall("Origin", []))):
            raise web.HTTPForbidden()
        return await handler(request)

    http.app.middlewares.insert(0, loopback_only)
    http.register_view(APIStatesView)
    zone = ZoneInfo("Asia/Shanghai")
    c.charges = ChargeRecorder(hass, SAMPLE_VIN, 67, timezone=zone)
    c.charge_history_index = ChargeHistoryIndex(hass, SAMPLE_VIN)
    c.daily_energy_v1 = DailyEnergyV1Store(hass, SAMPLE_VIN, time_zone=zone.key)
    c.energy_days = EnergyDayStore(hass, SAMPLE_VIN)
    for recorder in (c.charges, c.charge_history_index, c.daily_energy_v1, c.energy_days):
        await recorder.async_load()
    c.charges.attach_history(c.charge_history_index, official_available=False)
    await asyncio.to_thread(c.sync_archive.run, "set_migration_status", c.sync_vehicle_id, "complete")
    for frame in demo_drive(SAMPLE_VIN, time.time()):
        now = frame.collect_time / 1000
        c._sync_last_observation_id = await asyncio.to_thread(
            c.sync_archive.run, "ingest", c.sync_vehicle_id, frame.raw_layout, frame.native_raw,
            frame.source_timestamps, frame.collect_time, frame.coordinate_system)
        for kind, recorder in (("trip", c.trips), ("charge", c.charges)):
            before = c._sync_group_marker(kind)
            recorder.process(frame, now=now)
            await c._sync_associate_live_record(kind, now, before)
    assert len(c.trips.trips) == 1 and len(c.charges.sessions) == 1
    assert not c.trips.active and not c.charges.active
    hass.states.async_set("sensor.leapmotor_simulated_soc", "70", {
        "friendly_name": "模拟 C10 电量", "unit_of_measurement": "%"})


async def enable_lan(hass, entry, admin, *, history_only=False, media=False, bluetooth=False, paired=False,
                     view_edits=False):
    """Submit HA's real authenticated options forms without a physical account."""
    base = BASE + "/api/config/config_entries/options/flow"
    headers = {"Authorization": "Bearer " + admin}
    settings = {app_ha.ENABLED: True, app_ha.PAIR_LAN: True,
                app_ha.SCOPES_KEY: ["media"] if media else ["control", "mileage", "location"]}
    if view_edits:
        settings[app_ha.SCOPES_KEY].remove("location")
    if bluetooth or paired:
        settings[app_ha.SCOPES_KEY].append("bluetooth")
    if paired:
        settings[app_ha.SCOPES_KEY].append("bluetooth_key")
    if history_only:
        settings[app_ha.PAIR_HISTORY_ONLY] = True
    # Only suppress the cloud coordinator replacement in this loopback simulation.
    async with aiohttp.ClientSession() as client:
        assert (await client.post(base, json={"handler": entry.entry_id})).status == 401
        initial = await client.post(base, headers=headers, json={"handler": entry.entry_id})
        assert initial.status == 200, initial.status
        form = await initial.json()
        assert form["step_id"] == "init"
        url = base + "/" + form["flow_id"]
        preview = await client.post(url, headers=headers, json=settings)
        assert preview.status == 200, preview.status
        result = await preview.json()
        step = "leapmore_lan_history_pair" if history_only else "leapmore_lan_pair"
        assert result.get("step_id") == step, (result.get("step_id"), result.get("errors"))
        code = result["description_placeholders"]["code"]
        assert re.fullmatch(r"lmi1\.[a-f0-9]{32}\.[a-f0-9]{64}", code)
        with patch.object(config_entries.ConfigEntries, "async_schedule_reload"):
            saved = await client.post(url, headers=headers, json={})
        assert saved.status == 200 and (await saved.json())["type"] == "create_entry"
    assert code not in str(entry.options) and app_ha.PAIR_LAN not in entry.options
    return code


async def edit_device(entry, admin, changes):
    """Exercise the actual HA administrator form on the single synthetic full-mode registration."""
    base = BASE + "/api/config/config_entries/options/flow"
    headers = {"Authorization": "Bearer " + admin}
    async with aiohttp.ClientSession(headers=headers) as client:
        initial = await client.post(base, json={"handler": entry.entry_id})
        assert initial.status == 200
        form = await initial.json()
        assert form["step_id"] == "init"
        fields = {f["name"]: f for f in form["data_schema"]}
        data = {app_ha.ENABLED: True, app_ha.SCOPES_KEY: list(entry.options[app_ha.SCOPES_KEY])}
        for scope, enabled in changes.items():
            field = app_ha.DEVICE_FIELDS[scope]
            selector = fields[field]
            device, = selector["selector"]["select"]["options"]
            assert selector["default"] == ([] if enabled else [device["value"]])
            data[field] = [device["value"]] if enabled else []
        with patch.object(config_entries.ConfigEntries, "async_schedule_reload"):
            saved = await client.post(base + "/" + form["flow_id"], json=data)
        assert saved.status == 200 and (await saved.json())["type"] == "create_entry"
        assert not set(app_ha.DEVICE_FIELDS.values()).intersection(entry.options)


async def serve_browser(hass, entry, options):
    token = await access(hass, True)
    async with aiohttp.ClientSession() as http:
        headers = {"Origin": options.origin}
        check = await http.options(BASE + "/api/states", headers={
            **headers, "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "authorization"})
        assert check.status in (200, 204)
        assert check.headers.get("Access-Control-Allow-Origin") == options.origin
        headers["Authorization"] = "Bearer " + token
        states = await http.get(BASE + "/api/states", headers=headers)
        assert states.status == 200 and states.headers.get("Access-Control-Allow-Origin") == options.origin
        assert any(row["entity_id"] == "sensor.leapmotor_simulated_soc" for row in await states.json())
        denied = await http.get(BASE + "/api/states", headers={**headers, "Origin": "https://invalid.test"})
        assert denied.status == 403
        ws = await session(http, token)
        await ws.close()

    events = asyncio.Queue()
    loop = asyncio.get_running_loop()
    signals = (signal.SIGINT, signal.SIGTERM, signal.SIGUSR1, signal.SIGUSR2, signal.SIGHUP)
    if options.stale_report:
        signals += (signal.SIGURG,)
    for sig in signals:
        loop.add_signal_handler(sig, events.put_nowait, sig)
    path = options.credentials
    created = None
    try:
        if options.lan:
            code = await enable_lan(hass, entry, token, history_only=options.lan_history,
                                    media=options.packages, bluetooth=options.lan_bluetooth, paired=options.paired_phone,
                                    view_edits=options.view_edits)
            if options.paired_phone:
                from check_paired_phone import TestApproval
                hass.data[app_ha.MANAGER].service._phones.provider = TestApproval("C16")
            extra = {"lan": True, "history_only": options.lan_history}
            # An observer for the synthetic browser scenario. Never log the
            # device key, the request body, credentials or vehicle information.
            manager = hass.data[app_ha.MANAGER]
            dispatch = manager.handle_lan
            delay_first_access = options.slow_device_access

            async def observed(credential, epoch, operation, params):
                nonlocal delay_first_access
                event = {"op": operation}
                if operation == "pair":
                    # The real dispatch below validates the key. Never log its contents.
                    event["phone_key_present"] = "phone_key" in params
                if operation == "state":
                    event.update(view="view_id" in params, end_view="end_view" in params,
                                 refresh=params.get("refresh") is True,
                                 at_ms=round(time.monotonic() * 1000))
                if operation in ("control/submit", "control/status"):
                    event["id"] = params.get("request_id")
                    event["kind"] = params.get("command", {}).get("kind", "status")
                print("LAN_TEST", json.dumps(event, separators=(",", ":")), flush=True)
                if operation == "devices/access" and delay_first_access:
                    delay_first_access = False
                    print("HA test delayed first device switch", flush=True)
                    await asyncio.sleep(5)
                return await dispatch(credential, epoch, operation, params)

            manager.handle_lan = observed
        else:
            code = await enable_phone(hass, entry, media=options.packages)
            extra = {"ha_token": token}
        if options.packages:
            from check_package_media import expected
            extra["packages"] = await asyncio.to_thread(expected)
        # Write completely before atomically installing the new file. Never
        # truncate an existing path or follow an existing symlink.
        with NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8") as f:
            os.fchmod(f.fileno(), 0o600)
            json.dump({"url": BASE, "code": code, "pin": SAMPLE_PIN, "vin": SAMPLE_VIN, **extra}, f)
            f.flush()
            os.link(f.name, path)
            created = os.fstat(f.fileno())
        print("READY HA", const.__version__, "isolated local app test", flush=True)
        try:
            async with asyncio.timeout(options.duration):
                manager = hass.data[app_ha.MANAGER]
                while True:
                    action = await events.get()
                    if options.stale_report and action == signal.SIGURG:
                        coordinator = hass.data["leapmotor"][entry.entry_id]
                        local = coordinator.client
                        assert isinstance(local, LocalClient) and local.previous_report
                        assert coordinator.state.raw["sts"] == local.previous_report
                        assert coordinator.app_received_at - local.previous_report > 30 * 60_000
                        local.previous_report = None
                        await coordinator.async_refresh()
                        assert coordinator.last_update_success and now_ms() - coordinator.state.raw["sts"] < 60_000
                        print("HA test report fresh", flush=True)
                        continue
                    if action == signal.SIGHUP:
                        local = hass.data["leapmotor"][entry.entry_id].client
                        assert isinstance(local, LocalClient)
                        local.list_unavailable = not local.list_unavailable
                        print("HA test vehicle list", "offline" if local.list_unavailable else "online", flush=True)
                        continue
                    if (options.control_edits or options.view_edits) and action in (signal.SIGUSR1, signal.SIGUSR2):
                        enabled = action == signal.SIGUSR2
                        before = manager.devices(entry.entry_id)
                        changed = ("location", "media") if options.view_edits else ("control",)
                        await edit_device(entry, token, dict.fromkeys(changed, enabled))
                        assert before == manager.devices(entry.entry_id) and not manager.pending
                        active, = manager.editable_devices(entry).values()
                        assert all((s in active[1]) == enabled for s in changed)
                        if options.view_edits:
                            assert "control" in active[1]
                        print("HA same device", "views" if options.view_edits else "control",
                              "on" if enabled else "off", flush=True)
                        continue
                    if action == signal.SIGUSR1:
                        options_data = {**entry.options, app_ha.SCOPES_KEY: ["mileage"]}
                        await manager.configure(entry, options_data)
                        hass.config_entries.async_update_entry(entry, options=options_data)
                        print("HA permissions reduced", flush=True)
                    elif action == signal.SIGUSR2:
                        devices = list(manager.devices(entry.entry_id))
                        await manager.configure(entry, entry.options, revoke=devices)
                        print("HA devices revoked", flush=True)
                    else:
                        break
        except TimeoutError:
            pass
    finally:
        if created is not None:
            try:
                if os.path.samestat(created, path.lstat()):
                    path.unlink()
            except FileNotFoundError:
                pass
        for sig in signals:
            loop.remove_signal_handler(sig)


async def main(root, options):
    hass = core.HomeAssistant(str(root))
    loader.async_setup(hass)
    hass.config.skip_pip = True
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    await bootstrap.async_load_base_functionality(hass)
    hass.auth = await auth.auth_manager_from_config(hass, [], [])
    hass.config.api = ApiConfig(HOST, HOST, PORT, False)
    profile = getattr(http_const, "DEFAULT_SSL_PROFILE", "modern")
    http = hass.http = HomeAssistantHTTP(hass, None, None, None, [HOST], PORT, [], profile)
    archive = SyncArchive(root / "archive.sqlite", ha_compat=True)
    try:
        if hasattr(http, "async_bind"):
            await http.async_bind()
        origins = [options.origin] if options.serve else []
        await http.async_initialize(cors_origins=origins, use_x_forwarded_for=False, login_threshold=-1,
                                    is_ban_enabled=False, use_x_frame_options=True)
        assert await websocket_api.async_setup(hass, {})
        assert await leapmotor.async_setup(hass, {})
        if options.lan or not options.serve:
            from homeassistant.components.config.config_entries import (
                OptionManagerFlowIndexView, OptionManagerFlowResourceView)
            hass.data[loader.DATA_COMPONENTS]["leapmotor.config_flow"] = config_flow
            http.register_view(OptionManagerFlowIndexView(hass.config_entries.options))
            http.register_view(OptionManagerFlowResourceView(hass.config_entries.options))
            hass.data[app_ha.MANAGER].lan.allow_loopback = options.lan
        entry = test_entry("test-entry")
        # Use the real coordinator, archive, permission checks and state refresh path.
        # Replace transport and account renewal before starting HA or the first refresh.
        hass.config_entries._entries[entry.entry_id] = entry
        client = LocalClient()
        if options.paired_phone:
            client.vehicles[0].car_type = client.vehicles[0].series_name = "C16"
        if options.stale_report:
            client.previous_report = now_ms() - 115 * 60_000
        if options.packages:
            from check_package_media import attach
            attach(client)
        await asyncio.to_thread(archive.run, "open")
        assert archive.compact_memberships
        vehicle_id = await asyncio.to_thread(archive.run, "ensure_vehicle", SAMPLE_VIN, "Test", entry.entry_id, "")
        context = config_entries.current_entry.set(entry)
        try:
            c = LeapmotorCoordinator(hass, entry, ZoneInfo("Asia/Shanghai"))
        finally:
            config_entries.current_entry.reset(context)
        c.client, c.session = client, client.session
        c._renew_if_needed = lambda **kwargs: False
        c.light_first_refresh = True
        c.sync_archive, c.sync_vehicle_id = archive, vehicle_id
        c.trips = TripRecorder(hass, SAMPLE_VIN)
        await c.trips.async_load()
        if options.serve:
            await prepare_browser(hass, http, options.origin, c)
        else:
            client.frames[SAMPLE_VIN] = sample_frame(driving=True)
        hass.data["leapmotor"][entry.entry_id] = c
        hass.data["leapmotor"]["_sync_archive_v1"] = archive
        leapmotor._register_ws_api(hass)
        await hass.async_start()
        await c.async_refresh()
        assert c.last_update_success and c.app_received_at and c._sync_last_observation_id
        await http.start()
        if not hasattr(http, "async_bind") and (HOST, PORT) not in http.runner.addresses:
            raise RuntimeError("The temporary HA server did not own its loopback port")
        if options.serve:
            await serve_browser(hass, entry, options)
        else:
            await exercise(hass, entry, client)
    finally:
        await http.stop()
        await asyncio.to_thread(archive.run, "close")
        await asyncio.to_thread(archive.shutdown)
        await hass.async_stop(force=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--control-edits", action="store_true",
                        help="Test LAN control edits on one phone: SIGUSR1 removes, SIGUSR2 restores")
    parser.add_argument("--view-edits", action="store_true",
                        help="Change only the synthetic full-mode device's location and media permissions")
    parser.add_argument("--slow-device-access", action="store_true",
                        help="Delay only the first devices/access reply on the isolated LAN fixture")
    parser.add_argument("--stale-report", action="store_true",
                        help="Repeat a parked car report from 115 minutes ago until SIGURG on a control test")
    parser.add_argument("--serve", action="store_true", help="Run the foreground browser test server")
    parser.add_argument("--packages", action="store_true", help="Offer only an inert media pair to the test phone")
    parser.add_argument("--origin", help="Exact loopback web app origin or capacitor://localhost on iOS")
    parser.add_argument("--duration", type=int, default=900, help="Lifetime in seconds, default 900")
    parser.add_argument("--credentials", type=Path, help="New, temporary 0600 file for the browser test driver")
    parser.add_argument("--lan", action="store_true", help="Simulate encrypted LAN on the isolated loopback server")
    parser.add_argument("--lan-history", action="store_true", help="Issue a LAN invitation restricted to history")
    parser.add_argument("--lan-bluetooth", action="store_true",
                        help="With --serve --lan, also grant read-only Bluetooth status for the simulated car")
    parser.add_argument("--paired-phone", action="store_true", help="Mock issuer and real Android pairing grant")
    options = parser.parse_args()
    if options.view_edits and (not options.serve or not options.lan or options.lan_history or options.control_edits
                               or options.packages or options.paired_phone or options.lan_bluetooth):
        parser.error("--view-edits requires --serve --lan and a single full-mode view test")
    if options.slow_device_access and not (options.serve and options.lan and not options.lan_history):
        parser.error("--slow-device-access requires --serve --lan with a full-mode test phone")
    if options.control_edits and (not options.serve or not options.lan or options.lan_history
                                  or options.packages or options.paired_phone):
        parser.error("--control-edits requires --serve --lan with a full-mode test phone")
    if options.stale_report and not options.control_edits:
        parser.error("--stale-report requires --control-edits")
    if options.paired_phone and (not options.serve or not options.lan or options.packages or options.lan_history
                                 or options.lan_bluetooth):
        parser.error("--paired-phone requires an isolated --serve --lan fixture")
    if options.lan_bluetooth and (not options.serve or not options.lan or options.lan_history or options.packages):
        parser.error("--lan-bluetooth requires --serve --lan without --lan-history or --packages")
    if options.lan_history:
        if options.packages:
            parser.error("record-only access cannot include media")
        options.lan = True
    if options.serve:
        match = re.fullmatch(r"https?://(?:127\.0\.0\.1|localhost):([1-9][0-9]{0,4})", options.origin or "")
        if options.origin != "capacitor://localhost" and (not match or int(match[1]) > 65535):
            parser.error("provide a single loopback --origin with app port or capacitor://localhost")
        if not 1 <= options.duration <= 1200:
            parser.error("--duration must be between 1 and 1200 seconds")
        target = options.credentials
        if (not target or not target.is_absolute() or not target.parent.is_dir()
                or target.exists() or target.is_symlink()):
            parser.error("--credentials must point to a new file with an existing, private parent directory")
    elif options.origin or options.credentials or options.packages or options.lan:
        parser.error("use --serve for the local browser test")
    sys.addaudithook(local_only)
    with TemporaryDirectory(prefix="leapmore-ha-smoke-") as directory:
        asyncio.run(main(Path(directory), options))
