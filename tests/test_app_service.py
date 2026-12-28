"""Offline protocol, authorization, mapping and replay checks. No real cloud client traffic."""
from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from threading import Event
from uuid import uuid4

import pytest

# HACS-only layout, with no HA imported and no installed packages beyond the existing CI suite.
pkg = ModuleType("_leapmore_service")
pkg.__path__ = [str(Path(__file__).resolve().parents[1] / "custom_components" / "leapmotor")]
sys.modules[pkg.__name__] = pkg
from _leapmore_service import api, app_ha as ha, app_queries
from _leapmore_service.app_models import ArchiveSampleClock, CST, DAY, SCOPES, now_ms, recording_status, share_expiry
from _leapmore_service.app_service import AppError, AppService, Binding

REF = "test-car"
VIN = "SIMULATED-VIN"
TOKEN = "simulated-device"
PIN = "482759"
BODY = {"vehicle_ref": REF}
GRANTS = "110,120,130,161,170,171,180,190,192,193,230,240,301,320,360,361,370,400,440,480"
PLAN = {"isEnable": 0, "percent": 80, "circulation": 1, "cycles": "0,1,1,1,1,1,0",
        "beginTime": "23:30", "endTime": "07:00", "recharge": 1}


def frame(vin=VIN):
    now = now_ms()
    return api.parse_car_state({"code": 0, "data": {
        "vin": vin, "collectTimeMs": now, "isRightRearSeatFold": False,
        "signalMap": {
            "sts": now - 2000, "1298": 0, "1349": 0, "1318": 1001, "1319": 0, "1010": 0,
            "1258": 0, "100003": 0, "1204": 99, "1281": 0, "3636": 0, "3": 31.234, "2": 119.345,
            "1693": 0, "644": 25, "865": 0, "645": 0, "866": 0, "1724": 0, "2646": 235,
            "2653": "220", "2660": 0, "2667": "invalid", "2188": 220, "3262": 0,
            "3256": 300, "3257": 90, "3258": 390, "3260": 88,
            "1177": 320, "1178": -10, "47": True, "1197": False, "94": 1, "1149": 1,
            "1941": 2, "2183": -10, "2184": 21.5, "1938": 1, "3713": 3, "48": 0, "1182": -5,
            "2100": 0, "2101": 0, "2119": 1, "1879": 2, "3728": 0, "12277": 0,
            "49": 2, "50": 0, "1816": 0, "10709": 1, "10708": 0, "10707": -4,
        }}})


class SimulatedClient(api.LeapmotorClient):
    def __init__(self, vin=VIN):
        super().__init__(api.Session(car_vin=vin, operate_pwd="HA_PIN", user_id="mock"))
        self.cars = [api.Vehicle(vin=vin, car_id="fixed", car_type="C16", source="shared",
                                 raw={"moduleRights": "200,300,400", "expireTime": 0, "rightList": GRANTS,
                                      "abilities": "6,12,21,22,30,32,42,43,50,60,67,85,88,89,93",
                                      "year": "2025", "seatLayout": 3})]
        self.calls = []
        self.cloud = {"pin": {"code": 0}, "submit": {"code": 0, "data": {"msgID": "mock-msg"}},
                      "status": {"code": 0, "data": {"state": 1}},
                      "plan": dict(PLAN), "book": [], "preheat": []}

    def get_vehicle_list(self):
        self.calls.append("grants")
        return self.cars

    def global_call(self, *args, **kwargs):
        raise AssertionError("unexpected upstream request")

    def build_headers(self, *args, **kwargs):
        return {}

    def _encrypted_pwd(self):
        assert self.session.operate_pwd == PIN
        return "never-exposed"

    def verify_operate_pwd(self, vin):
        assert vin == self.session.car_vin and self.session.operate_pwd == PIN
        assert self.session.operate_pwd_mode == "aes_jwt"
        self.calls.append("pin")
        if callback := self.cloud.get("on_pin"):
            callback()
        return self.cloud["pin"]

    def _legacy_vehicle_base(self, vin):
        return "https://fake.invalid"

    def _legacy_params(self, fields):
        return fields

    def _http(self, method, url, headers, body=None, form=False):
        assert url.startswith("https://fake.invalid/") and method == "POST"
        return self.car_call(api.EP_REMOTE_CTL, body, method, form)

    def car_call(self, path, params=None, method="GET", form=False):
        if path in (api.EP_REMOTE_CTL, api.EP_HEALTHY_CHARGE):
            assert method == "POST" and form and params["oppwd"] == "never-exposed"
            self.calls.append((int(params.get("cmdid", 480)), params["carvin"],
                               json.loads(params["state"]) if "cmdid" in params else params["state"]))
            if self.cloud.get("offline"):
                raise TimeoutError("private test details")
            return self.cloud["submit"]
        if path == api.EP_REMOTE_CTL_QUERY:
            self.calls.append(("query", params["msgID"]))
            return self.cloud["status"]
        if path == api.EP_VEHICLE_CONFIG:
            return {"code": 0, "data": {"config": {"3": self.cloud["plan"]}}}
        if path == api.EP_MILEAGE_DETAIL:
            day = datetime.fromtimestamp(params["endtime"] / 1000, CST).date().isoformat()
            return {"code": 0, "data": {"totalEnergy": 100, "totalmileage": 2000,
                      "deliveryDays": 80, "totalAccumulatedMileage": 120,
                      "detail": [{"day": day, "accumulatedMileage": 30}]}}
        if path == api.EP_LASTWEEK_EC:
            self.calls.append("energy")
            return {"code": 0, "data": {"driverEC": "5", "acEC": "1", "otherEC": 0}}
        if path == api.EP_ENERGY_RANK:
            return {"code": 0, "data": {"rankResult": {"rank": "15 %", "hundredKmEC": 12.5}}}
        if path == api.EP_PLUG_ENERGY:
            return {"code": 0, "data": {"hundredKmEC": {"oc100km": 4.3}}}
        if path == api.EP_CHARGE_DETAIL:
            if pages := self.cloud.get("pages"):
                assert method == "POST" and params["vin"] == VIN
                return pages[params["pageNum"] - 1]
            row = {"chargeGunStartTs": 1760000000000, "chargeGunEndTs": 1760000020000,
                   "chargeType": "QUICK", "chargeInEnergy": 1.5, "chargeStartLatitude": "35",
                   "chargeStartLongitude": "105", "owner": "hidden"}
            return {"code": 0, "data": {"list": [row, row]}}
        if path in ("v3/api/carpicture/3d/key", api.EP_CAR_PICTURE, api.EP_CHASSIS_QUERY):
            if "media_reply" in self.cloud:
                return self.cloud["media_reply"]
            return {"code": 0, "data": self.cloud["media"]}
        raise AssertionError("unhandled test operation")

    def get_preparation_schedule(self, vin):
        return {"code": 0, "data": {"controls": self.cloud["book"]}}

    def get_preheat_schedule(self, vin):
        return {"code": 0, "data": {"controls": self.cloud["preheat"]}}

    def fetch_asset_zip(self, vin, key, **kwargs):
        assert key in ("private-h5", "private-src")
        return b"PK-test"


class Host:
    def __init__(self, path):
        self.client = SimulatedClient()
        self.vin = VIN
        self.vehicle = self.client.cars[0]
        self.state = frame()
        self.app_received_at = now_ms()
        self.reev = True
        self.session_problem = ""
        self.refreshes = 0
        self.authorizations = {TOKEN: [Binding(REF, "one", SCOPES, self)]}
        self.path = path / "journal.sqlite"
        self.service = AppService("test", self.path, self.resolve)

    async def resolve(self, token):
        return self.authorizations.get(token, [])

    async def async_refresh(self):
        self.refreshes += 1
        await asyncio.sleep(0)

    def allow(self, *scopes):
        self.authorizations[TOKEN] = [Binding(REF, "one", frozenset(scopes), self)]

    def call(self, op, params=None, token=TOKEN):
        values = {} if op in ("info", "vehicles") else dict(BODY)
        values.update(params or {})
        return asyncio.run(self.service.handle(op, values, token))

    def submit(self, command, **overrides):
        params = request(command)
        params.update(overrides)
        return self.call("control/submit", params)


@pytest.fixture
def host(tmp_path):
    return Host(tmp_path)


def request(command):
    return {**BODY, "command": command, "request_id": str(uuid4()), "vin": VIN, "pin": PIN,
            "expires_at": now_ms() + 60_000}


def denied(code):
    return pytest.raises(AppError, match="^" + code + "$")


def test_device_access_reports_only_its_own_switch_without_upstream_grants(host):
    host.session_problem = "expired"
    host._rate_limited_until = float("inf")
    second = SimpleNamespace(vin="SECOND")
    host.authorizations[TOKEN].append(Binding("other", "one", frozenset({"state"}), second))
    assert host.call("devices/access") == {"vehicleId": REF, "control": True}
    assert host.call("devices/access", {"vehicle_ref": "other"}) == {"vehicleId": "other", "control": False}
    with denied("invalid_format"):
        host.call("devices/access", {"device_id": "other"})
    with denied("vehicle_unavailable"):
        host.call("devices/access", {"vehicle_ref": "missing"})
    with denied("unauthorized"):
        host.call("devices/access", token="not-paired")
    with denied("rate_limited"):
        host.call("state")
    host.authorizations[TOKEN] = [Binding(REF, "one", SCOPES, host, history_only=True)]
    with denied("forbidden"):
        host.call("devices/access")
    host.allow("state", "mileage")
    assert host.call("devices/access") == {"vehicleId": REF, "control": False}
    host.allow("control")
    with denied("forbidden"):
        host.call("devices/access")
    assert not host.client.calls and not host.refreshes


def test_bootstrap_access_resolver_cannot_be_used_to_authorize_any_vehicle_data(host):
    async def offline(token):
        raise AppError("upstream_unavailable")

    host.service = AppService("test", host.path, offline, resolve_access=host.resolve)
    assert host.call("devices/access") == {"vehicleId": REF, "control": True}
    for op in ("info", "vehicles", "state", "capabilities", "bluetooth/status", "control/submit"):
        with denied("upstream_unavailable"):
            host.call(op)
    host.authorizations.clear()
    with denied("unauthorized"):
        host.call("devices/access")
    assert not host.client.calls


@pytest.mark.parametrize("response, expected", [
    ({"_status": 500, "_raw": "upstream details"}, "upstream_unavailable"),
    ({"_status": 502, "code": 0}, "upstream_unavailable"),
    ({"_status": 408}, "upstream_unavailable"),
    ({"code": -1, "message": "network timeout"}, "upstream_unavailable"),
    ({"_status": 500, "code": 401}, "upstream_auth"),
    ({"_status": 403, "code": -1}, "forbidden"),
    ({"_status": 429, "code": -1}, "rate_limited"),
    ({"_status": 503, "code": 40}, "forbidden"),
    ({"_raw": "not a list"}, "unavailable"),
    (None, "unavailable"),
])
def test_vehicles_transport_error_is_safe_and_preserves_existing_denials(response, expected):
    from _leapmore_service.app_models import check_vehicle_list_transport, cloud_data
    with denied(expected):
        check_vehicle_list_transport(response)
        cloud_data(response, VIN)
    check_vehicle_list_transport({"code": 0, "data": {}})


def test_cloud_failure_after_pin_keeps_local_switch_and_blocks_submission_and_replay(host):
    command = request({"kind": "find"})
    original = host.client.get_vehicle_list

    def interrupted():
        raise AppError("upstream_unavailable")

    host.client.cloud["on_pin"] = lambda: setattr(host.client, "get_vehicle_list", interrupted)
    with denied("upstream_unavailable"):
        host.call("control/submit", command)
    assert host.call("devices/access")["control"]
    with denied("upstream_unavailable"):
        host.call("vehicles")
    host.client.get_vehicle_list = original
    with denied("upstream_unavailable"):
        host.call("control/submit", command)
    assert host.client.calls.count("pin") == 1
    assert not any(isinstance(call, tuple) for call in host.client.calls)


@pytest.mark.parametrize("value", [True, False, 0, 1, None, "false"])
def test_parking_photo_capability_is_explicit_and_scoped(host, value):
    host.client.cars[0].raw["parkingPhotoSupported"] = value
    host.allow("state", "media", "location")
    row = host.call("vehicles")[0]
    if type(value) is bool:
        assert row["parkingPhotoSupported"] is value
    else:
        assert "parkingPhotoSupported" not in row
    for scope in ("location", "media"):
        host.allow("state", scope)
        assert "parkingPhotoSupported" not in host.call("vehicles")[0]


def test_vehicle_recording_status_is_scoped_and_independent_of_refresh(host):
    last = now_ms() - 600_000
    host.sync_archive = SimpleNamespace(ready=True)
    host.sync_vehicle_id = "private-id"
    host.options = {"record": False}
    host.sampling = {"last_at": last, "last_poll_at": now_ms(), "gaps": 2,
                     "pause_reason": "private-reason", "latitude": "private-latitude"}
    host.app_collecting = False
    expected = {"enabled": False, "collecting": False, "lastSampleAt": last, "gapCount": 2,
                "archiveReady": True, "problem": None}
    assert host.call("vehicles")[0]["recording"] == expected
    assert host.call("state", {"refresh": True})["receivedAt"] > last
    assert host.call("vehicles")[0]["recording"] == expected
    host.options["record"] = host.app_collecting = True
    host.sampling.update(paused=True, last_poll_at=now_ms())
    assert host.call("vehicles")[0]["recording"] == {**expected, "enabled": True}
    host.sampling.update(paused=False, last_at=now_ms())
    assert host.call("vehicles")[0]["recording"] == {
        **expected, "enabled": True, "collecting": True, "lastSampleAt": host.sampling["last_at"]}
    host.authorizations[TOKEN] = [Binding(REF, "one", SCOPES, host, history_only=True)]
    assert host.call("vehicles")[0]["recording"]["collecting"] is True
    with denied("forbidden"):
        host.call("state")
    host.allow("state", "location")
    assert "recording" not in host.call("vehicles")[0]
    host.allow("state", "mileage")
    host.vehicle.raw["moduleRights"] = "200,300"
    assert "recording" not in host.call("vehicles")[0]


@pytest.mark.parametrize("attr,value,error", [
    ("session_problem", "upstream_auth", "upstream_auth"),
    ("car_state_problem", "rate_limited", "rate_limited"),
    ("record_problem", "archive_unavailable", "archive_unavailable"),
    ("session_problem", "private-login", "unavailable"),
    ("car_state_problem", "location or error details", "unavailable"),
    ("record_problem", {"secret": "private-log"}, "unavailable"),
])
def test_recording_problem_never_exposes_host_details(host, attr, value, error):
    setattr(host, attr, value)
    host.app_collecting = True
    host.sampling = {"last_at": "1234567890", "gaps": True}
    host.options = {"record": "private-token"}
    assert host.call("vehicles")[0]["recording"] == {
        "enabled": None, "collecting": False, "lastSampleAt": None,
        "gapCount": None, "archiveReady": None, "problem": error}


def test_unknown_sampling_is_not_a_derived_state_timestamp(host):
    assert host.state and host.app_received_at
    assert host.call("vehicles")[0]["recording"] == {
        "enabled": None, "collecting": None, "lastSampleAt": None,
        "gapCount": None, "archiveReady": None, "problem": None}
    assert not host.call("info")["collecting"]
    host.sync_archive = SimpleNamespace(ready=False)
    host.app_collecting = True
    status = host.call("vehicles")[0]["recording"]
    assert status["archiveReady"] is False and status["collecting"] is False
    assert status["problem"] == "archive_unavailable"
    host._rate_limited_until = now_ms() / 1000 + 60
    assert recording_status(host)["problem"] == "rate_limited"


def test_ha_recording_baseline_accepts_only_fresh_advancing_measurements():
    clock = ArchiveSampleClock()
    now = now_ms()

    def sample(at, collected):
        return api.parse_car_state({"code": 0, "data": {
            "vin": VIN, "collectTime": collected, "signalMap": {"1204": 70, "sts": at}}})

    clock.observe(sample(now, now), now)
    clock.observe(sample(now, now + 1_000), now + 1_000)
    assert clock.last_sample_at is None
    clock.observe(sample(now + 2_000, now + 3_000), now + 3_000)
    assert clock.last_sample_at == now + 3_000
    for timestamp in (now - 10_000, now + 2_000, now + DAY, "invalid"):
        clock.observe(sample(timestamp, now + 4_000), now + 4_000)
    clock.observe(sample(now + 5_000, now + 5_000), now + DAY)
    assert clock.last_sample_at == now + 3_000
    for delta in (6_000, 6_000, 7_000):
        old = api.parse_t03_car_state({"code": 0, "data": {
            "vin": VIN, "collectTime": now + delta, "signal": {"soc": 70}}}, VIN)
        clock.observe(old, now + delta)
    assert clock.last_sample_at == now + 7_000


def test_vehicle_model_signals_preserve_missing_doors(host):
    state = host.call("state")
    assert state["doorOpen"] == [None] * 4 and state["windshieldDefrost"] is None
    host.state.raw.update({"1277": 1, "1278": 0, "1279": "1", "1280": 255, "1945": True})
    state = host.call("state")
    assert state["doorOpen"] == [True, False, True, None] and state["windshieldDefrost"] is True


def test_minimal_state_isolated_and_strict_identifiers(host):
    assert host.call("info")["protocol_version"] == 1
    for op in ("checkin", "control/raw", "car_call", "bluetooth/key", "login"):
        with denied("unsupported"):
            host.call(op)
    with denied("unauthorized"):
        host.call("vehicles", token="other")
    with denied("vehicle_unavailable"):
        host.call("state", {"vehicle_ref": "other"})
    with denied("vehicle_unavailable"):
        asyncio.run(host.service.handle("state", {}, TOKEN))
    with denied("invalid_format"):
        host.call("state", {"refresh": 1})
    with denied("invalid_format"):
        host.call("state", {"vin": VIN})
    vehicles = host.call("vehicles")
    assert len(vehicles) == 1
    v = vehicles[0]
    assert v["shared"] and not v["boundOwner"] and v["shareExpiresAt"] == 0 and v["year"] == 2025
    assert all(v["grants"].values()) and "400" not in v["commandRights"]
    assert not any(s in str(v) for s in ("HA_PIN", "moduleRights", "phone", "account_id"))
    state = host.call("state")
    assert state["locationAllowed"] and state["mileageAllowed"] and state["controlAllowed"]
    assert state["soc"] == 0 and state["rangeKm"] == 390 and state["rangeReadings"]["mode"] == "CLTC"
    assert state["rangeReadings"]["combined"] == 390 and state["rangeReadings"]["evidence"] == "fuel-range"
    assert state["windowPercent"] == [None, 0, 0, 0] and state["windowOpen"] is False
    assert state["tirePressureKpa"] == [235, 220, 0, None]
    assert state["insideTempC"] == 0 and state["outsideTempC"] is None
    assert state["climateTempC"] == 21.5 and state["climateMode"] == "heat"
    assert state["chargingPowerKw"] == 3.2 and state["charging"] == "charging"
    assert state["batteryHeating"] is None and state["batteryMinTempC"] == -5
    assert host.state.native_raw["1182"] == -5
    assert state["seatLevels"]["thirdRight"]["heat"] == 0 and state["seatVent"] == 0
    assert state["foldedSeats"] == {"rearRight": False} and state["fridges"]["front"]["target"] == -4
    assert state["reportedAt"] < state["updatedAt"] <= state["receivedAt"]
    assert state["coordinateSystem"] == "gcj02" and state["latitude"] == 31.234
    host.allow("state", "bluetooth")
    assert host.call("vehicles")[0]["grants"]["control"] is False
    host.options = {"record": False}
    assert host.call("info")["collecting"] is False
    assert host.call("diagnostics/read_identity") == {"identity": "vehicle", "region": "default", "matches": True}


def test_bluetooth_status_only_reports_current_door_access(host):
    expected = {"enrollment": "unsupported", "reason": "device_binding_unverified",
                "continuation": "unsupported"}
    host.allow("state", "control")
    with denied("forbidden"):
        host.call("bluetooth/status")
    assert not host.client.calls
    host.allow("state", "bluetooth")
    assert host.call("bluetooth/status") == {**expected, "door_access": "not_paired"}
    host.allow("state", "bluetooth", "control")
    assert host.call("bluetooth/status") == {**expected, "door_access": "allowed"}
    host.vehicle.raw.update(rightList="120")
    assert host.call("bluetooth/status") == {**expected, "door_access": "not_granted"}
    host.vehicle.raw.update(rightList="110", moduleRights="300,400")
    assert host.call("bluetooth/status") == {**expected, "door_access": "not_granted"}
    assert host.client.calls == ["grants"] * 4
    with denied("invalid_format"):
        host.call("bluetooth/status", {"door_access": "allowed"})


@pytest.mark.parametrize("temp_key", ["minSingleTemp", "minBatteryTemp"])
def test_legacy_t03_no_fabricated_report_or_optimism(host, temp_key):
    host.state = api.parse_t03_car_state({"code": 0, "data": {"vin": VIN,
        "collectTime": now_ms(), "signal": {"soc": 33, "expectedMileage": 250,
                                          "speed": 0, temp_key: "-3.5"}}}, VIN)
    state = host.call("state")
    assert host.state.native_raw[temp_key] == "-3.5" and "1182" not in host.state.native_raw
    assert state["batteryMinTempC"] == -3.5
    assert state["reportedAt"] is None and state["recordingFallbackAt"] == state["updatedAt"]
    assert state["soc"] == 33 and state["rangeKm"] == 250
    assert state["locked"] is None and state["windowOpen"] is None
    assert state["charging"] == "unknown" and state["tirePressureKpa"] == [None] * 4


def test_permission_intersection_and_ambiguous_binding(host):
    host.allow("state")
    v = host.call("vehicles")[0]
    assert v["commandRights"] == [] and not any(v["grants"].values())
    state = host.call("state")
    assert not state["locationAllowed"] and not state["mileageAllowed"] and not state["controlAllowed"]
    for key in ("latitude", "longitude", "odometer", "coordinateSystem"):
        assert host.call("state")[key] is None
    for op in ("statistics/rank", "bluetooth/status", "plans/preheat", "control/verify", "media/pictures"):
        with denied("forbidden"):
            host.call(op)
    host.allow(*SCOPES)
    host.vehicle.raw.update(moduleRights="200", rightList="")
    assert not any(host.call("vehicles")[0]["grants"].values())
    with denied("forbidden"):
        host.submit({"kind": "lock", "locked": True})
    host.vehicle.raw.update(rightList="110", moduleRights="300,400")
    with denied("forbidden"):
        host.submit({"kind": "lock", "locked": False})
    host.vehicle.raw.update(expireTime=now_ms() - 1)
    with denied("forbidden"):
        host.call("state")
    host.vehicle.raw.update(expireTime=0, durationType=1)
    with denied("forbidden"):
        host.call("state")
    host.client.cars.append(host.vehicle)
    with denied("vehicle_unavailable"):
        host.call("vehicles")
    host.client.cars.clear()
    with denied("vehicle_unavailable"):
        host.call("state")
    assert "pin" not in host.client.calls and host.refreshes == 0


@pytest.mark.parametrize("raw,expected", [
    ({"expireTime": "2027-02-29 00:00:00"}, -1), ({"expireTime": "2026-01-01 08:00:00"}, 1767225600000),
    ({"expireTime": "1767225600"}, 1767225600000), ({"expireTime": 1767225600000}, 1767225600000),
    ({"durationType": "1"}, -1), ({"durationType": 0}, 0), ({"expireTime": "bad"}, -1)])
def test_expiry(raw, expected):
    assert share_expiry(raw) == expected


def test_source_vin_change_and_unloaded_coord(host):
    host.state.source_vin = "DIFFERENT"
    with denied("vehicle_unavailable"):
        host.call("state")
    host.state = frame()
    host.client.cars = [deepcopy(host.vehicle)]
    host.client.cars[0].car_id = "replacement"
    with denied("vehicle_unavailable"):
        host.call("state")
    host.authorizations[TOKEN] *= 2
    with denied("vehicle_unavailable"):
        host.call("vehicles")


def test_upstream_downgrade_during_refresh_redacts_new_state(host):
    async def downgrade():
        host.vehicle.raw.update(moduleRights="", rightList="")
        host.state = frame()

    host.async_refresh = downgrade
    state = host.call("state", {"refresh": True})
    for key in ("mileageAllowed", "controlAllowed", "locationAllowed"):
        assert state[key] is False
    for key in ("latitude", "longitude", "odometer", "coordinateSystem"):
        assert state[key] is None


def test_unknown_time_and_failed_poll_never_describe_fresh_state(host):
    host.last_update_success = False
    assert host.call("state")["freshness"] == "offline"
    host.state = api.parse_car_state({"code": 0, "data": {"vin": VIN, "signalMap": {"1204": 0}}})
    state = host.call("state")
    assert state["freshness"] == "unknown" and state["updatedAt"] == 0
    assert state["reportedAt"] is None and state["soc"] == 0
    with denied("stale_state"):
        host.submit({"kind": "find"})


def test_same_car_coalesces_and_checks_revocation_after_wait(host):
    async def run():
        host.authorizations["secondary"] = [Binding(REF, "two", frozenset({"state"}), host)]
        args = {"refresh": True, **BODY}
        first, second = await asyncio.gather(host.service.handle("state", args, TOKEN),
                                             host.service.handle("state", args, "secondary"))
        assert host.refreshes == 1 and first["latitude"] and second["latitude"] is None

        async def unload():
            host.authorizations.clear()
        host.async_refresh = unload
        with denied("unauthorized"):
            await host.service.handle("state", args, TOKEN)
    asyncio.run(run())


@pytest.mark.parametrize("command,code,payload", [
    ({"kind": "lock", "locked": True}, 110, {"value": "lock"}),
    ({"kind": "trunk", "open": False}, 130, {"value": "false"}),
    ({"kind": "shade", "open": True}, 240, {"value": "10"}),
    ({"kind": "find"}, 120, {"value": "true"}),
    ({"kind": "window", "position": "half"}, 230, {"value": "5"}),
    ({"kind": "seat", "position": "rearRight", "feature": "vent", "level": 3},
        370, {"position": "right_rear", "level": "3"}),
    ({"kind": "seat", "position": "thirdRight", "feature": "seat", "level": 1},
        301, {"position": "right_third", "level": "1"}),
    ({"kind": "cabinHeat", "feature": "steeringHeat", "on": True}, 320, {"level": "2"}),
    ({"kind": "cabinHeat", "feature": "mirrorHeat", "on": False}, 440, {"value": "1"}),
    ({"kind": "climate", "mode": "heat", "temp": 23.5, "on": True, "fan": 7}, 170,
        {"mode": "hot", "temperature": "23.5", "position": "all", "operate": "manual",
         "windlevel": 7, "wshld": "0", "circle": "out"}),
    ({"kind": "climate", "mode": "def", "temp": 24, "on": True, "fan": 7, "preset": True}, 170,
        {"mode": "nohotcold", "temperature": "24", "position": "all", "operate": "auto",
         "windlevel": 7, "wshld": "2", "circle": "in"}),
    ({"kind": "stopCharge"}, 193, {"value": "finish"}),
    ({"kind": "charge", "health": True}, 480, 1),
    ({"kind": "navigation", "destination": {"name": "Test place", "lat": 30, "lon": 120,
                                                        "address": "Mock address"}}, 180,
        {"addressname": "Test place", "latitude": "30", "longitude": "120",
         "address": "Mock address", "addresskey": "", "linenum": "0"}),
    ({"kind": "prepare", "content": {"steeringWheelHeatCtrl": {"enable": True, "value": "2"}}}, 360,
        {"steeringWheelHeatCtrl": {"enable": True, "value": "2"}}),
])
def test_only_declared_commands_are_encoded(host, command, code, payload):
    result = host.submit(command)
    assert (code, VIN, payload) in host.client.calls
    assert host.client.calls.count("pin") == 1 and host.client.session.operate_pwd == "HA_PIN"
    assert result["vehicleId"] == REF and result["vin"] == VIN and result["sentAt"] > 0
    assert result["commandId"] == (code if code != 480 else None)
    assert "mock-msg" not in json.dumps(result)
    assert host.call("control/status", {"request_id": result["msgId"]}) == "confirmed"
    assert ("query", "mock-msg") in host.client.calls
    storage = host.path.read_bytes()
    for private in (f'"{PIN}"', "HA_PIN", "Test place", "Mock address", "never-exposed", VIN, "119.345", TOKEN):
        assert private.encode() not in storage


@pytest.mark.parametrize("command,error", [
    ({"kind": "car_call", "url": "fake"}, "unsupported"),
    ({"kind": "lock", "locked": False, "cmdid": 1}, "invalid_format"),
    ({"kind": "lock", "locked": 1}, "invalid_format"),
    ({"kind": "window", "position": "full"}, "unsupported"),
    ({"kind": "unlockChargeConnector"}, "stale_state"),
    ({"kind": "sentry", "on": True}, "forbidden"),
    ({"kind": "seat", "feature": "vent", "position": "thirdRight", "level": 3}, "forbidden"),
    ({"kind": "seat", "feature": "vent", "position": "copilot", "level": True}, "invalid_format"),
    ({"kind": "seat", "feature": "seat", "position": "copilot", "level": 1}, "stale_state"),
    ({"kind": "navigation", "destination": {"name": "x", "address": "", "lat": 91, "lon": 100}}, "invalid_format"),
    ({"kind": "climate", "on": True, "mode": "heat", "fan": 6, "temp": 17.25}, "invalid_format"),
    ({"kind": "climate", "on": True, "mode": "hot", "fan": 6, "temp": 24}, "invalid_format"),
    ({"kind": "prepare", "content": {"method": "lock"}}, "invalid_format"),
    ({"kind": "prepare", "content": {"seat_setting": {"enable": True, "isHeat": True,
                                                     "left_front": "12"}}}, "invalid_format"),
    ({"kind": "charge", "plan": {"limit": 49}}, "invalid_format"),
    ({"kind": "charge", "plan": {"days": [0, 0]}}, "invalid_format"),
    ({"kind": "preheat", "edit": {"start": "26:30", "days": [7], "enabled": True}}, "invalid_format"),
    ({"kind": "prepareSchedule", "edit": {"action": "delete"}}, "invalid_format"),
])
def test_invalid_or_forbidden_controls_never_reach_pin(host, command, error):
    with denied(error):
        host.submit(command)
    assert "pin" not in host.client.calls


def test_charge_unlock_sentry_owner_and_cabin_guards(host):
    host.state.raw["1149"] = 2
    host.submit({"kind": "unlockChargeConnector"})
    assert (192, VIN, {"operation": "unlock"}) in host.client.calls
    host.vehicle.source = "owner"
    host.submit({"kind": "sentry", "on": True, "onlyWhenParkedOff": True})
    assert (400, VIN, {"value": "on"}) in host.client.calls
    host.state.raw["isRightRearSeatFold"] = 1
    with denied("stale_state"):
        host.submit({"kind": "seat", "position": "rearRight", "feature": "vent", "level": 1})
    host.vehicle.raw["rightList"] = "360"
    with denied("forbidden"):
        host.submit({"kind": "prepare", "content": {"steeringWheelHeatCtrl": {"enable": True, "value": "2"}}})


def test_stale_or_moving_and_expired_commands_blocked(host):
    command = {"kind": "find"}
    with denied("expired"):
        host.submit(command, expires_at=now_ms() - 1)
    with denied("expired"):
        host.submit(command, expires_at=now_ms() + 120_000)
    with denied("invalid_format"):
        host.submit(command, pin="abcd")
    with denied("vehicle_unavailable"):
        host.submit(command, vin="OTHER")
    host.state.raw["sts"] -= DAY
    with denied("stale_state"):
        host.submit(command)
    host.state = frame()
    host.state.raw["1319"] = 30
    with denied("stale_state"):
        host.submit(command)
    assert "pin" not in host.client.calls


def parked_poll(host, **changes):
    """A successful cloud call can return an unchanged, hours-old vehicle report."""
    previous = now_ms() - 3 * 3_600_000
    host.state.raw["sts"] = previous

    async def poll():
        host.refreshes += 1
        host.state = frame()
        host.state.raw.update({"sts": previous, **changes})
        host.app_received_at = now_ms()
        host.last_update_success = True

    host.async_refresh = poll
    return previous


@pytest.mark.parametrize("command,code", [
    ({"kind": "find"}, 120),
    ({"kind": "lock", "locked": True}, 110),
    ({"kind": "climate", "mode": "heat", "temp": 23.5, "on": True, "fan": 7}, 170),
])
def test_repeated_parked_report_after_online_check_keeps_age_and_sends_once(host, command, code):
    previous = parked_poll(host)
    body = request(command)
    result = host.call("control/submit", body)
    assert result["before"]["reportedAt"] == previous
    assert result["before"]["freshness"] == "stale"
    assert result["before"]["receivedAt"] == host.app_received_at
    assert host.call("control/submit", body) == result
    assert host.refreshes == host.client.calls.count("pin") == 1
    assert [c[0] for c in host.client.calls if isinstance(c, tuple)] == [code]


@pytest.mark.parametrize("position,value", [("closed", "0"), ("vent", "2"), ("half", "5")])
def test_delayed_c10_windows_require_online_parked_check_and_send_once(host, position, value):
    host.vehicle.car_type = "C10"
    previous = parked_poll(host)
    body = request({"kind": "window", "position": position})
    result = host.call("control/submit", body)
    assert result["before"]["freshness"] == "stale" and result["before"]["reportedAt"] == previous
    assert host.call("control/submit", body) == result
    assert host.refreshes == host.client.calls.count("pin") == 1
    assert [c for c in host.client.calls if isinstance(c, tuple)] == [(230, VIN, {"value": value})]


@pytest.mark.parametrize("changes", [{"1319": 3}, {"1258": 1}, {"1010": None}])
def test_delayed_c10_windows_blocked_if_not_confirmed_parked(host, changes):
    host.vehicle.car_type = "C10"
    parked_poll(host, **changes)
    with denied("stale_state"):
        host.submit({"kind": "window", "position": "vent"})
    assert "pin" not in host.client.calls and not any(isinstance(call, tuple) for call in host.client.calls)


@pytest.mark.parametrize("changes", [
    {"1319": 3}, {"1319": None}, {"1258": 1}, {"1010": 1}, {"1010": 2},
    {"1010": 3}, {"1010": None},
])
def test_delayed_report_requires_explicit_stopped_parked_state(host, changes):
    parked_poll(host, **changes)
    with denied("stale_state"):
        host.submit({"kind": "find"})
    assert "pin" not in host.client.calls


@pytest.mark.parametrize("command", [
    {"kind": "stopCharge"}, {"kind": "unlockChargeConnector"},
    {"kind": "sentry", "on": True},
    {"kind": "climate", "mode": "heat", "temp": 23.5, "on": True, "fan": 7, "temperatureOnly": True},
])
def test_delayed_report_cannot_confirm_state_specific_command(host, command):
    host.vehicle.source = "owner"
    parked_poll(host, **({"1149": 2} if command["kind"] == "unlockChargeConnector" else {}))
    with denied("stale_state"):
        host.submit(command)
    assert "pin" not in host.client.calls


@pytest.mark.parametrize("failure", ["cache", "earlier", "offline", "future"])
def test_delayed_report_requires_this_command_successful_read(host, failure):
    parked_poll(host)
    poll = host.async_refresh

    async def unsuccessful():
        saved = host.state
        await poll()
        if failure == "cache":
            host.state = saved
        elif failure == "earlier":
            host.app_received_at -= 1_000
        elif failure == "offline":
            host.last_update_success = False
        else:
            host.app_received_at += 30_000

    host.async_refresh = unsuccessful
    with denied("stale_state"):
        host.submit({"kind": "find"})
    assert "pin" not in host.client.calls


def test_parked_check_repeated_after_pin_and_before_dispatch(host):
    parked_poll(host)
    host.client.cloud["on_pin"] = lambda: host.state.raw.update({"1010": 3, "1319": 18})
    with denied("stale_state"):
        host.submit({"kind": "find"})
    assert "pin" in host.client.calls
    assert not any(isinstance(row, tuple) for row in host.client.calls)


def test_control_verify_and_fail_closed_bad_pin(host):
    assert host.call("control/verify", {"vin": VIN, "pin": PIN}) == {"verified": True}
    for error, response in (("pin_rejected", {"code": 4}), ("upstream_auth", {"code": 401}),
                            ("pin_unset", {"code": 49}), ("pin_locked", {"code": 70}),
                            ("upstream_auth", {"code": 3}), ("unavailable", {"code": 200}),
                            ("rate_limited", {"code": 1023}), ("unavailable", {}),
                            ("unavailable", {"_status": 502, "code": 0}),
                            ("pin_rejected", {"code": 0, "data": False}),
                            ("forbidden", {"code": 40})):
        host.client.cloud["pin"] = response
        with denied(error):
            host.submit({"kind": "find"})
    assert not [c for c in host.client.calls if isinstance(c, tuple)]


def test_revoke_while_verifying_pin(host):
    host.client.cloud["on_pin"] = host.authorizations.clear
    with denied("unauthorized"):
        host.submit({"kind": "find"})
    assert "pin" in host.client.calls and not any(isinstance(row, tuple) for row in host.client.calls)


def test_cloud_revoke_while_verifying_pin(host):
    host.client.cloud["on_pin"] = lambda: host.vehicle.raw.update(rightList="110")
    with denied("forbidden"):
        host.submit({"kind": "find"})
    assert host.client.calls.count("grants") == 2
    assert not any(isinstance(row, tuple) for row in host.client.calls)


def test_cancel_while_verifying_pin_never_submits(host):
    started, release = Event(), Event()

    def block():
        started.set()
        assert release.wait(3)

    async def cancel():
        host.client.cloud["on_pin"] = block
        params = request({"kind": "find"})
        pending = asyncio.create_task(host.service.handle("control/submit", params, TOKEN))
        assert await asyncio.to_thread(started.wait, 3)
        pending.cancel()
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await pending
        with denied("expired"):
            await host.service.handle("control/submit", params, TOKEN)

    asyncio.run(cancel())
    assert "pin" in host.client.calls and not any(isinstance(row, tuple) for row in host.client.calls)


def test_cloud_throttling_sets_coordinator_cooldown_once(host):
    def cooldown(_):
        host._rate_limited_until = float("inf")
        host.client.calls.append("cooldown")

    host._enter_rate_limit = cooldown
    host.client.cloud["pin"] = {"code": 1023}
    with denied("rate_limited"):
        host.submit({"kind": "find"})
    with denied("rate_limited"):
        host.call("state")
    assert host.client.calls == ["grants", "pin", "cooldown"]


@pytest.mark.parametrize("reply", [{"code": -1}, {"_status": 503, "code": 0}, {"_raw": "invalid"}, {}])
def test_ambiguous_post_response_never_replayed(host, reply):
    host.client.cloud["submit"] = reply
    params = request({"kind": "find"})
    for _ in range(2):
        with denied("delivery_unknown"):
            host.call("control/submit", params)
    assert host.client.calls.count((120, VIN, {"value": "true"})) == 1


@pytest.mark.parametrize("reply", [{"code": 0, "result": False}, {"code": 0, "data": False}])
def test_explicit_negative_submit_is_never_an_acceptance(host, reply):
    host.client.cloud["submit"] = reply
    params = request({"kind": "find"})
    with denied("unavailable"):
        host.call("control/submit", params)
    assert host.call("control/status", {"request_id": params["request_id"]}) == "failed"


def test_replay_and_restart_recover_original_receipt(host):
    args = request({"kind": "find"})
    async def race():
        return await asyncio.gather(*(host.service.handle("control/submit", args, TOKEN) for _ in range(2)))
    first, duplicate = asyncio.run(race())
    assert first == duplicate
    with denied("conflict"):
        host.call("control/submit", {**args, "command": {"kind": "lock", "locked": True}})
    host.authorizations["other"] = [Binding(REF, "second", SCOPES, host)]
    with denied("forbidden"):
        host.call("control/status", {"request_id": args["request_id"]}, token="other")
    host.authorizations["repaired"] = [Binding(REF, "one", SCOPES, host)]
    with denied("forbidden"):
        host.call("control/status", {"request_id": args["request_id"]}, token="repaired")
    with denied("conflict"):
        host.call("control/submit", args, token="repaired")
    host.service = AppService("test", host.path, host.resolve)
    with denied("delivery_unknown"):
        host.call("control/submit", args)
    assert host.call("control/status", {"request_id": args["request_id"]}) == "confirmed"
    assert host.client.calls.count((120, VIN, {"value": "true"})) == 1
    assert host.client.calls.count("pin") == 1


def test_ambiguous_delivery_and_io_failure(host):
    host.client.cloud["offline"] = True
    args = request({"kind": "find"})
    for _ in range(2):
        with denied("delivery_unknown"):
            host.call("control/submit", args)
    assert host.call("control/status", {"request_id": args["request_id"]}) == "pending"
    host.service = AppService("test", host.path / "missing" / "journal", host.resolve)
    with denied("unavailable"):
        host.submit({"kind": "find"})
    assert host.client.calls.count("pin") == 1


@pytest.mark.parametrize("source", ["owner", "shared"])
@pytest.mark.parametrize("rights", ["190", "480", "190,480", "", None])
def test_explicit_appointment_and_health_grants_are_independent(host, source, rights):
    # Some owner responses omit rightList. The paired backend never treats
    # ownership or the legacy Vehicle.can() default as permission to control.
    host.vehicle.source = source
    if rights is None:
        host.vehicle.raw.pop("rightList")
    else:
        host.vehicle.raw["rightList"] = rights
    granted = set((rights or "").split(","))
    flags = {item["key"]: item["status"] for item in host.call("capabilities")}
    assert (flags["charge"] == "available") == ("190" in granted)
    assert (flags["healthCharging"] == "available") == ("480" in granted)
    assert host.call("state")["charging"] == "charging"
    plan = {"kind": "charge", "plan": {"limit": 83}}
    health = {"kind": "charge", "health": True}
    if "190" in granted:
        assert host.call("plans/charge")["percent"] == 80
        receipt = host.submit(plan)
        host.client.cloud["plan"]["percent"] = 83
        assert host.call("control/charge-plan", {"before": receipt["plan"], "patch": plan["plan"]})
    else:
        with denied("forbidden"):
            host.call("plans/charge")
        with denied("forbidden"):
            host.submit(plan)
        with denied("forbidden"):
            host.call("control/charge-plan", {"before": PLAN, "patch": plan["plan"]})
    if "480" in granted:
        host.submit(health)
        assert (480, VIN, 1) in host.client.calls
    else:
        with denied("forbidden"):
            host.submit(health)


@pytest.mark.parametrize("missing", ["device", "right", "module"])
def test_charge_plan_reads_and_writes_require_device_and_car_access(host, missing):
    if missing == "device":
        host.allow("state", "mileage")
    elif missing == "module":
        host.vehicle.raw["moduleRights"] = "300,400"
    else:
        host.vehicle.raw["rightList"] = "110,193,480"

    def no_plan_fetch(_):
        raise AssertionError("unauthorized config fetch")

    host.client.get_car_config = no_plan_fetch
    assert host.call("state")["charging"] == "charging"
    with denied("forbidden"):
        host.call("plans/charge")
    with denied("forbidden"):
        host.call("control/charge-plan", {"before": PLAN, "patch": {"limit": 85}})
    with denied("forbidden"):
        host.submit({"kind": "charge", "plan": {"limit": 85}})
    assert "pin" not in host.client.calls


def test_charge_plan_conflict_merge_and_real_readback(host):
    assert host.call("plans/charge") == {"percent": 80, "beginTime": "23:30", "endTime": "07:00",
                                        "days": [1, 2, 3, 4, 5], "enabled": False}
    host.state.raw["48"] = 1
    with denied("conflict"):
        host.submit({"kind": "charge", "plan": {"limit": 88}})
    host.state.raw["48"] = 0
    host.submit({"kind": "charge", "plan": {"limit": 88}})
    result = host.submit({"kind": "charge", "plan": {"start": "22:00", "days": [0, 5]}})
    assert result["plan"]["percent"] == 88
    assert host.client.calls[-1][2]["chargesoc"] == 88 and host.client.calls[-1][2]["cycles"] == "1,0,0,0,0,1,0"
    params = {"before": result["plan"], "patch": result["planPatch"]}
    assert host.call("control/charge-plan", params) is False
    host.client.cloud["plan"].update(beginTime="22:00", percent=88, cycles="5,7")
    assert host.call("control/charge-plan", params) is True


def test_appointments_edit_merge_toggle_delete_preserve_unknown_metadata(host):
    content = {"rearMirrorHeating": {"enable": True, "value": "2"}}
    result = host.submit({"kind": "prepareSchedule", "edit": {"action": "save", "time": "07:42", "days": [1, 3],
                          "preset": {"name": "Office", "content": content}}})
    target = result["preparationTarget"]["target"]
    host.client.cloud["book"] = [{**target, "accountId": "private"}]
    assert host.call("plans/preparation") == [target]
    with denied("conflict"):
        host.submit({"kind": "prepareSchedule", "edit": {"action": "toggle", "previous": {**target, "name": "stale"}}})
    toggle = host.submit({"kind": "prepareSchedule", "edit": {"action": "toggle", "previous": target}})
    assert toggle["preparationTarget"]["target"]["enable"] is False
    assert "private" not in str(toggle) and host.client.calls[-1][2]["controls"][0]["accountId"] == "private"
    host.submit({"kind": "prepareSchedule", "edit": {"action": "delete", "previous": target}})
    assert host.client.calls[-1][2]["controls"] == []
    heat = host.submit({"kind": "preheat", "edit": {"enabled": True, "start": "08:00", "days": [1, 2]}})
    host.client.cloud["preheat"] = host.client.calls[-1][2]["controls"]
    assert host.call("plans/preheat") == [heat["preheatTarget"]]
    with denied("conflict"):
        host.submit({"kind": "preheat", "edit": {"enabled": False, "start": "09:00", "days": [0]}})
    host.submit({"kind": "preheat", "edit": {"previous": heat["preheatTarget"], "enabled": False,
                                            "start": "09:00", "days": [0]}})
    assert host.client.calls[-1][2]["controls"][0]["on"] == "0"


def test_energy_statistics_range_coverage_and_mileage_visibility(host):
    now = now_ms()
    today = datetime.fromtimestamp(now / 1000, CST).date().isoformat()
    dates = {"from": today, "through": today}
    rows = host.call("statistics/energy", {"days": 3})
    assert rows[-1] == {"day": today, "km": 30, "kwh": 6, "efficiency": 20}
    assert rows[0]["km"] is None and rows[0]["efficiency"] is None
    host.call("statistics/energy", {"days": 3})
    assert host.client.calls.count("energy") == 3
    assert host.call("statistics/mileage-days", dates) == [{"day": today, "km": 30}]
    summary = host.call("statistics/mileage-summary")
    assert summary["totalKm"] == 2000 and summary["monthKm"] == 120 and summary["deliveryDays"] == 80
    assert summary["totalEnergy"] is None and summary["lifetimeFrom"] < now
    assert host.call("statistics/lifetime", {"from": summary["lifetimeFrom"]}) == 100
    assert host.call("statistics/fuel") == 4.3
    assert host.call("statistics/rank") == {"rank": "15%", "efficiency": 12.5}
    parts = {"drive": 5, "climate": 1, "other": 0}
    assert host.call("statistics/composition", dates) == parts
    assert host.call("statistics/weekly", dates) == {**dates, "parts": parts}
    with denied("invalid_format"):
        host.call("statistics/energy", {"days": 32})
    with denied("invalid_format"):
        host.call("statistics/weekly", {"from": "2026-12-01", "through": "2026-02-31"})
    host.vehicle.raw["moduleRights"] = "200,300"
    with denied("forbidden"):
        host.call("statistics/rank")


def test_partial_energy_before_midnight_never_used_as_full_day(host, monkeypatch):
    late = int(datetime(2026, 12, 14, 23, 56, tzinfo=CST).timestamp() * 1000)
    monkeypatch.setattr(app_queries, "now_ms", lambda: late)
    host.call("statistics/energy", {"days": 1})
    monkeypatch.setattr(app_queries, "now_ms", lambda: late + 6 * 60_000)
    host.call("statistics/energy", {"days": 2})
    assert host.client.calls.count("energy") == 3
    host.call("statistics/energy", {"days": 1, "through": late - 60_000})
    assert host.client.calls.count("energy") == 4
    host.call("statistics/energy", {"days": 2})
    assert host.client.calls.count("energy") == 4


def test_charge_records_validate_every_page_and_row(host):
    item = {"chargeGunStartTs": 1760000000000, "chargeGunEndTs": 1760000020000, "chargeInEnergy": 4.6}
    first = {"code": 0, "data": {"total": 2, "list": [item]}}
    second = {"code": 0, "data": {"total": 2, "list": [{**item, "chargeGunEndTs": 1760000030000}]}}
    host.client.cloud["pages"] = [first, second]
    assert len(host.call("statistics/charges")) == 2
    host.client.cloud["pages"][1] = {"code": 1023}
    with denied("rate_limited"):
        host.call("statistics/charges")
    host.client.cloud["pages"][1] = second
    second["data"]["list"][0]["carVin"] = "OTHER"
    with denied("vehicle_unavailable"):
        host.call("statistics/charges", {"includeLocation": True})


def test_charge_location_requires_device_and_upstream_permission(host):
    rows = host.call("statistics/charges", {"includeLocation": True})
    assert len(rows) == 1 and rows[0]["energyBasis"] == "official" and rows[0]["type"] == "dc"
    assert rows[0]["position"]["lat"] == 35 and "owner" not in rows[0]
    assert "position" not in host.call("statistics/charges")[0]
    host.allow("state", "mileage")
    assert "position" not in host.call("statistics/charges", {"includeLocation": True})[0]
    host.allow(*SCOPES)
    host.vehicle.raw["moduleRights"] = "200,400"
    assert "position" not in host.call("statistics/charges", {"includeLocation": True})[0]


def test_media_no_keys_or_signed_urls_and_size_bounded(host, monkeypatch):
    url = "https://lp-carnet.oss-cn-hangzhou.aliyuncs.com/item?signature=private"
    host.client.cloud["media"] = {"fileUrl": url, "shareBindUrl": url, "vin": VIN, "uploadTime": 123,
        "h5Key": "private-h5", "srcKey": "private-src",
        "modelParam": {"carType": "C10", "year": 2025, "privateKey": "never", "colorCode": "A123"}}
    photo = "data:image/png;base64,YWJj"
    monkeypatch.setattr(app_queries, "_picture", lambda candidate: photo if candidate == url else None)
    assert host.call("media/pictures") == [photo]
    assert host.call("media/parking") == {"url": photo, "uploadTime": 123}
    manifest = host.call("media/manifest", {"purpose": "model"})
    assert manifest["data"]["modelType"] == 3 and manifest["picture"]["urls"] == [photo]
    packages = host.call("media/packages")
    assert packages["h5"] and packages["src"] and packages["modelParam"]["colorCode"] == "A123"
    for private in ("private", "never", "signature", "h5Key", "srcKey", VIN):
        assert private not in json.dumps([manifest, packages])
    host.client.cloud["media"].update(modelType=2)
    with denied("picture_only"):
        host.call("media/packages")
    host.client.cloud["media"] = {}
    with denied("no_model"):
        host.call("media/packages")
    host.client.cloud["media"] = {"vin": "OTHER"}
    with denied("vehicle_unavailable"):
        host.call("media/packages")
    host.allow("state", "media")
    with denied("forbidden"):
        host.call("media/parking")
    with denied("invalid_format"):
        host.call("media/pictures", {"url": url})


def test_unsupported_parking_skips_cloud_even_if_an_older_phone_requests_a_photo(host, monkeypatch):
    host.vehicle.raw["parkingPhotoSupported"] = False
    monkeypatch.setattr(SimulatedClient, "get_chassis_picture", lambda *_: pytest.fail("unexpected parking request"))
    assert host.call("media/parking") == {"url": None, "uploadTime": None}
    host.allow("state", "media")
    with denied("forbidden"):
        host.call("media/parking")


def test_picture_fallback_and_model_year(host):
    host.vehicle.raw["year"] = "25 款"
    assert host.call("vehicles")[0]["year"] == 2025
    host.client.cloud["media_reply"] = {"code": 100}
    assert host.call("media/parking") == {"url": None, "uploadTime": None}
    assert host.call("media/pictures") == []
    host.client.cloud["media_reply"] = {"code": 0, "data": {
        "modelType": 3, "shareBindUrl": "https://fake.invalid/key",
        "modelParam": {"carType": "C10", "year": "2024款"}}}
    manifest = host.call("media/manifest", {"purpose": "model"})
    assert manifest["picture"] == {"urls": [], "carType": "C10", "year": 2024}
    with denied("unavailable"):
        host.call("media/manifest", {"purpose": "picture"})


@pytest.mark.parametrize("url", ["https://127.0.0.1/", "https://localhost/", "https://leapmotor.com.fake/",
                                  "http://a.leapmotor.com:8080/", "https://user@foo.leapmotor.com/x",
                                  "https://a.leapmotor.com/x#secret", "file:///tmp/path"])
def test_media_rejects_other_origins_without_network(url):
    with denied("unavailable"):
        app_queries._picture(url)


class Store:
    def __init__(self):
        self.saved = None
        self.writable = True

    async def async_save(self, value):
        if self.writable:
            self.saved = deepcopy(value)

    async def async_load(self):
        return deepcopy(self.saved)


def home_assistant(host):
    async def lookup(user_id):
        return ADMIN if user_id == ADMIN.id else OTHER if user_id == OTHER.id else None

    entry = SimpleNamespace(entry_id="entry", data={"vin": VIN, "account_id": "account-A", "vehicle_source": "shared"},
                            options={ha.ENABLED: True, ha.REF: REF, ha.SCOPES_KEY: list(SCOPES - {"state"})})
    host.entry = entry
    host.client.session.account_id = entry.data["account_id"]
    hass = SimpleNamespace(data={"leapmotor": {"entry": host}}, config=SimpleNamespace(path=lambda *parts: host.path),
                           auth=SimpleNamespace(async_get_user=lookup),
                           config_entries=SimpleNamespace(async_entries=lambda domain: [entry]))
    return ha.Manager(hass, Store(), None)


ADMIN = SimpleNamespace(id="one", is_admin=True, is_active=True)
OTHER = SimpleNamespace(id="two", is_admin=True, is_active=True)
USER = SimpleNamespace(id="one", is_admin=False, is_active=True)
TLS = SimpleNamespace(secure=True, remote="10.0.0.10")
INSECURE = SimpleNamespace(secure=False, remote="10.0.0.10")


def test_ha_cleartext_requires_direct_loopback():
    def request(host, **headers):
        return SimpleNamespace(secure=False, remote="127.0.0.1",
                               headers=headers, url=SimpleNamespace(host=host))
    assert ha._secure(request("127.0.0.1"))
    assert ha._secure(request("localhost"))
    assert not ha._secure(request("proxy.example"))
    assert not ha._secure(request("localhost", Forwarded="for=example.invalid"))
    assert not ha._secure(request("127.0.0.1", **{"X-Forwarded-Proto": "http"}))


def test_ha_admin_and_device_auth_persistence_and_revoke(host):
    manager = home_assistant(host)
    params = {"code": "ABC001", "device_id": str(uuid4()), "label": "phone"}
    async def run():
        await manager.configure(host.entry, host.entry.options, code=params["code"])
        with denied("forbidden"):
            await manager.handle("pair", params, "", USER, TLS)
        with denied("forbidden"):
            await manager.handle("pair", params, "", ADMIN, INSECURE)
        result = await manager.handle("pair", params, "", ADMIN, TLS)
        token = result["token"]
        assert token not in str(manager.store.saved) and "ABC001" not in str(manager.store.saved)
        assert VIN not in str(manager.store.saved) and "HA_PIN" not in str(manager.store.saved)
        with denied("unauthorized"):
            await manager.handle("pair", params, "", ADMIN, TLS)
        with denied("unauthorized"):
            await manager.handle("state", BODY, token, OTHER, TLS)
        restart = ha.Manager(manager.hass, manager.store, manager.store.saved)
        assert (await restart.handle("state", BODY, token, ADMIN, TLS))["vehicleId"] == REF
        host.app_unloading = True
        with denied("unavailable"):
            await restart.handle("state", BODY, token, ADMIN, TLS)
        host.app_unloading = False
        manager.hass.data["leapmotor"].pop(host.entry.entry_id)
        with denied("unavailable"):
            await restart.handle("vehicles", {}, token, ADMIN, TLS)
        manager.hass.data["leapmotor"][host.entry.entry_id] = host
        assert (await restart.handle("state", BODY, token, ADMIN, TLS))["vehicleId"] == REF
        host.entry.data["account_id"] = "account-B"
        with denied("unauthorized"):
            await restart.handle("state", BODY, token, ADMIN, TLS)
        host.entry.data["account_id"] = "account-A"
        lookup = restart.hass.auth.async_get_user

        async def demoted(_):
            return USER

        restart.hass.auth.async_get_user = demoted
        with denied("forbidden"):
            await restart.handle("state", BODY, token, ADMIN, TLS)
        restart.hass.auth.async_get_user = lookup
        with denied("unauthorized"):
            await restart.handle("devices/revoke", {"device_id": "wrong"}, token, ADMIN, TLS)
        await restart.handle("devices/revoke", {"device_id": params["device_id"]}, token, ADMIN, TLS)
        with denied("unauthorized"):
            await restart.handle("state", BODY, token, ADMIN, TLS)
    asyncio.run(run())


def test_ha_runtime_login_and_ambiguous_legacy_vin_must_match(host):
    manager = home_assistant(host)
    entry = host.entry
    params = {"code": "ABC123", "device_id": str(uuid4()), "label": "phone"}

    async def run():
        await manager.configure(entry, entry.options, code=params["code"])
        host.client.session.account_id = "account-B"
        with denied("vehicle_unavailable"):
            await manager.handle("pair", params, "", ADMIN, TLS)
        host.client.session.account_id = "account-A"
        token = (await manager.handle("pair", params, "", ADMIN, TLS))["token"]
        host.client.session.account_id = "account-B"
        with denied("unauthorized"):
            await manager.handle("vehicles", {}, token, ADMIN, TLS)
        host.client.session.account_id = "account-A"
        other = SimpleNamespace(entry_id="other", data={"car_vin": f" {VIN.lower()} "})
        manager.hass.config_entries.async_entries = lambda domain: [entry, other]
        with denied("unauthorized"):
            await manager.handle("vehicles", {}, token, ADMIN, TLS)

    asyncio.run(run())


def test_ha_legacy_login_never_relies_on_vehicle_owner_id(host):
    manager = home_assistant(host)
    entry = host.entry
    session = host.client.session
    entry.data.pop("account_id")
    session.account_id = ""
    entry.data["user_id"] = session.user_id
    params = {"code": "ABC123", "device_id": str(uuid4()), "label": "phone"}

    async def run():
        with denied("vehicle_unavailable"):
            await manager.configure(entry, entry.options, code=params["code"])
        entry.data["phone"], session.phone = "+86 000 0000 0001", "00000000001"
        await manager.configure(entry, entry.options, code=params["code"])
        token = (await manager.handle("pair", params, "", ADMIN, TLS))["token"]
        assert session.phone not in str(manager.store.saved)
        session.user_id = entry.data["user_id"] = "shared-owner"
        assert (await manager.handle("vehicles", {}, token, ADMIN, TLS))[0]["id"] == REF
        session.phone = entry.data["phone"] = "00000000002"
        with denied("unauthorized"):
            await manager.handle("vehicles", {}, token, ADMIN, TLS)

    asyncio.run(run())


def test_ha_history_invitation_cannot_be_claimed_with_ordinary_pairing(host):
    manager = home_assistant(host)
    entry = host.entry
    params = {"code": "HISTORY01", "device_id": str(uuid4()), "label": "phone"}

    async def run():
        await manager.configure(entry, entry.options, code=params["code"], history_only=True, history_location=True)
        invitation = deepcopy(manager.pending)
        queued = next(iter(invitation.values()))
        assert queued["history_only"]
        assert set(queued["grants"]["entry"]["scopes"]) == {"state", "mileage", "location"}
        assert params["code"] not in str(invitation)
        with denied("history_only"):
            await manager.handle("pair", params, "", ADMIN, TLS)
        assert invitation == manager.pending and not manager.devices("entry") and not manager.store.saved
        claimed = {**params, "purpose": "history"}
        result = await manager.handle("pair", claimed, "", ADMIN, TLS)
        assert not manager.pending
        stored = next(iter(manager.store.saved["devices"].values()))
        assert stored["history_only"] and stored["grants"] == queued["grants"]
        with denied("unauthorized"):
            await manager.handle("pair", claimed, "", ADMIN, TLS)
        token = result["token"]
        restart = ha.Manager(manager.hass, manager.store, manager.store.saved)
        assert not (await restart.handle("vehicles", {}, token, ADMIN, TLS))[0]["grants"]["control"]
        for method in ("state", "control/submit", "plans/charge", "history/trips/end"):
            with denied("forbidden"):
                await restart.handle(method, BODY, token, ADMIN, TLS)
        # Purpose belongs to the invitation. Existing vehicle options and the
        # next ordinary code keep the administrator's original scope.
        assert "control" in entry.options[ha.SCOPES_KEY]
        normal = {**params, "device_id": str(uuid4()), "code": "NORMAL02"}
        await restart.configure(entry, entry.options, code=normal["code"])
        ordinary = await restart.handle("pair", normal, "", ADMIN, TLS)
        assert (await restart.handle("state", BODY, ordinary["token"], ADMIN, TLS))["controlAllowed"]
        with denied("forbidden"):
            await restart.handle("state", BODY, token, ADMIN, TLS)

    asyncio.run(run())


def test_ha_history_invitation_requires_mileage_for_every_vehicle(host):
    manager = home_assistant(host)
    first, second = host.entry, Host(host.path.parent)
    second.vin = second.vehicle.vin = "OTHER-VIN"
    second.client.session.account_id = "account-B"
    second.entry = SimpleNamespace(entry_id="other", data={"vin": second.vin, "account_id": "account-B"},
                                   options={ha.ENABLED: True, ha.REF: "two", ha.SCOPES_KEY: ["control"]})
    manager.hass.data["leapmotor"]["other"] = second
    manager.hass.config_entries.async_entries = lambda domain: [first, second.entry]
    params = {"code": "HISTORY02", "device_id": str(uuid4()), "label": "phone", "purpose": "history"}

    async def issue(options):
        await manager.configure(first, options, code=params["code"], extra=["other"], history_only=True, history_location=True)

    async def run():
        with denied("forbidden"):
            await issue({**first.options, ha.ENABLED: False})
        with denied("mileage_required"):
            await issue({**first.options, ha.SCOPES_KEY: ["media"]})
        with denied("mileage_required"):
            await issue(first.options)
        assert not manager.pending and not manager.store.saved
        second.entry.options[ha.SCOPES_KEY] = ["control", "mileage"]
        await issue(first.options)
        invitation = next(iter(manager.pending.values()))
        assert set(invitation["grants"]["other"]["scopes"]) == {"state", "mileage"}
        second.entry.options[ha.SCOPES_KEY] = ["control"]
        with denied("forbidden"):
            await manager.handle("pair", params, "", ADMIN, TLS)
        assert not manager.store.saved and manager.pending
        second.entry.options[ha.SCOPES_KEY] = ["control", "mileage", "location"]
        token = (await manager.handle("pair", params, "", ADMIN, TLS))["token"]
        cars = await manager.handle("vehicles", {}, token, ADMIN, TLS)
        assert {car["id"]: car["grants"]["location"] for car in cars} == {REF: True, "two": False}
        assert all(car["grants"]["mileage"] and not car["grants"]["control"] for car in cars)
    asyncio.run(run())


def test_ha_two_devices_history_only_and_disable_never_regrant(host):
    manager = home_assistant(host)
    entry = host.entry

    async def pair(code, **extra):
        await manager.configure(entry, entry.options, code=code)
        p = {"code": code, "device_id": str(uuid4()), "label": "phone", **extra}
        return await manager.handle("pair", p, "", ADMIN, TLS)

    async def run():
        first = await pair("ABC001")
        second = await pair("ABC002", purpose="history")
        assert len(manager.devices(entry.entry_id)) == 2
        with denied("forbidden"):
            await manager.handle("control/verify", {**BODY, "vin": VIN, "pin": PIN}, second["token"], ADMIN, TLS)
        with denied("forbidden"):
            await manager.handle("plans/charge", BODY, second["token"], ADMIN, TLS)
        history = await manager.handle("vehicles", {}, second["token"], ADMIN, TLS)
        assert history[0]["grants"] == {"control": False, "location": False, "mileage": True}
        await manager.configure(entry, entry.options, revoke=[first["device_id"]])
        with denied("unauthorized"):
            await manager.handle("vehicles", {}, first["token"], ADMIN, TLS)
        with denied("forbidden"):
            await manager.handle("state", BODY, second["token"], ADMIN, TLS)
        await manager.configure(entry, {**entry.options, ha.SCOPES_KEY: ["mileage"]})
        await manager.configure(entry, entry.options)
        narrowed = await manager.handle("vehicles", {}, second["token"], ADMIN, TLS)
        assert narrowed[0]["grants"] == {"control": False, "location": False, "mileage": True}
        await manager.configure(entry, {ha.ENABLED: False})
        await manager.configure(entry, entry.options)
        with denied("unauthorized"):
            await manager.handle("vehicles", {}, second["token"], ADMIN, TLS)
        entry.options[ha.SCOPES_KEY] = ["control"]
        with denied("forbidden"):
            await pair("ABC003", purpose="history")
    asyncio.run(run())


@pytest.mark.parametrize("history", [True, False])
def test_ha_grant_migration_persists_purpose_and_rejects_damaged_records(host, history):
    manager = home_assistant(host)

    async def run():
        entry = host.entry
        params = {"device_id": str(uuid4()), "label": "phone", "code": "ABC123"}
        if history:
            params["purpose"] = "history"
        await manager.configure(entry, entry.options, code=params["code"])
        token = (await manager.handle("pair", params, "", ADMIN, TLS))["token"]
        saved = deepcopy(manager.store.saved)
        old = next(iter(saved["devices"].values()))
        assert old.pop("history_only") is history
        old["version"] = 1
        if history:
            # Older enrollment truncated the phone name before stripping spaces.
            old["label"] = "仅记录 ·"
        restarted = ha.Manager(manager.hass, manager.store, saved)
        assert await restarted.handle("info", {}, token, ADMIN, TLS)
        upgraded = next(iter(manager.store.saved["devices"].values()))
        assert upgraded["history_only"] is history and upgraded["version"] == 2
        upgraded["label"] = "new display name"
        restarted = ha.Manager(manager.hass, manager.store, deepcopy(manager.store.saved))
        if history:
            with denied("forbidden"):
                await restarted.handle("state", BODY, token, ADMIN, TLS)
        else:
            assert await restarted.handle("state", BODY, token, ADMIN, TLS)
        for changes in ({"version": 3}, {"history_only": None}, {"history_only": 1}):
            damaged = deepcopy(manager.store.saved)
            next(iter(damaged["devices"].values())).update(changes)
            blocked = ha.Manager(manager.hass, manager.store, damaged)
            with denied("unauthorized"):
                await blocked.handle("vehicles", {}, token, ADMIN, TLS)
        await restarted.handle("devices/revoke", {"device_id": params["device_id"]}, token, ADMIN, TLS)
        with denied("unauthorized"):
            await restarted.handle("vehicles", {}, token, ADMIN, TLS)

    asyncio.run(run())


def test_ha_silent_store_failure_blocks_access_and_does_not_regrant(host):
    manager = home_assistant(host)
    params = {"code": "ABC001", "device_id": str(uuid4()), "label": "phone"}

    async def run():
        entry = host.entry
        await manager.configure(entry, entry.options, code=params["code"])
        manager.store.writable = False
        with denied("unavailable"):
            await manager.handle("pair", params, "", ADMIN, TLS)
        assert manager.devices(entry.entry_id) == {}
        manager.store.writable = True
        await manager.configure(entry, entry.options, code=params["code"])
        token = (await manager.handle("pair", params, "", ADMIN, TLS))["token"]
        manager.store.writable = False
        with denied("unavailable"):
            await manager.configure(entry, entry.options, revoke=[params["device_id"]])
        with denied("unavailable"):
            await manager.handle("state", BODY, token, ADMIN, TLS)
        manager.store.writable = True
        await manager.configure(entry, entry.options)
        assert manager.store.saved["devices"] == {}
        with denied("unauthorized"):
            await manager.handle("state", BODY, token, ADMIN, TLS)

    asyncio.run(run())


def test_concurrent_single_use_code_and_expiration(host):
    manager = home_assistant(host)
    params = {"code": "A001", "device_id": str(uuid4()), "label": "phone"}
    async def run():
        await manager.configure(host.entry, host.entry.options, code=params["code"])
        results = await asyncio.gather(*(manager.handle("pair", params, "", ADMIN, TLS) for _ in range(2)),
                                       return_exceptions=True)
        assert sum(isinstance(result, dict) for result in results) == 1
        await manager.configure(host.entry, host.entry.options, code=params["code"])
        next(iter(manager.pending.values()))["until"] = 0
        with denied("unauthorized"):
            await manager.handle("pair", params, "", ADMIN, TLS)
    asyncio.run(run())


def test_multiple_ha_cars_scoped_separately_and_disabled_independently(host):
    manager = home_assistant(host)
    first, second = host.entry, Host(host.path.parent)
    other_vin = "SECOND-TEST-CAR"
    second.vin = second.vehicle.vin = second.client.session.car_vin = other_vin
    second.state = frame(other_vin)
    second.entry = SimpleNamespace(entry_id="other", data={"vin": other_vin, "account_id": "another"},
                                    options={ha.ENABLED: True, ha.REF: "two", ha.SCOPES_KEY: ["mileage"]})
    second.client.session.account_id = second.entry.data["account_id"]
    manager.hass.data["leapmotor"]["other"] = second
    manager.hass.config_entries.async_entries = lambda domain: [second.entry, first]

    async def run():
        params = {"code": "A10000", "device_id": str(uuid4()), "label": "simulator"}
        await manager.configure(first, first.options, code=params["code"], extra=["other"])
        token = (await manager.handle("pair", params, "", ADMIN, TLS))["token"]
        vehicles = {item["id"]: item for item in await manager.handle("vehicles", {}, token, ADMIN, TLS)}
        assert vehicles[REF]["grants"]["location"] is True
        assert vehicles["two"]["grants"] == {"location": False, "control": False, "mileage": True}
        state = await manager.handle("state", {"vehicle_ref": "two", "refresh": True}, token, ADMIN, TLS)
        assert host.refreshes == 0 and second.refreshes == 1
        assert state["vehicleId"] == "two" and state["latitude"] is None and state["odometer"] == 1001
        await manager.configure(first, {ha.ENABLED: False})
        with denied("vehicle_unavailable"):
            await manager.handle("state", BODY, token, ADMIN, TLS)
        assert [v["id"] for v in await manager.handle("vehicles", {}, token, ADMIN, TLS)] == ["two"]
        await manager.configure(second.entry, second.entry.options, revoke=[params["device_id"]])
        with denied("unauthorized"):
            await manager.handle("vehicles", {}, token, ADMIN, TLS)

    asyncio.run(run())


def test_vehicle_view_lifetime_and_capacity(monkeypatch):
    from _leapmore_service import app_models

    # Advance just the timer used by VehicleViews, without sleeping or changing
    # the event loop used by the rest of the service tests.
    loop = asyncio.new_event_loop()
    now = 100.0
    monkeypatch.setattr(loop, "time", lambda: now)
    monkeypatch.setattr(app_models, "asyncio", SimpleNamespace(get_running_loop=lambda: loop))
    changes = []
    views = app_models.VehicleViews(lambda: changes.append(views.active))
    try:
        assert app_models.VIEW_SECONDS == 6 and app_models.VIEW_TTL == 18
        assert views.update("phone", "one")
        timer = views._timer
        assert timer.when() == 118
        now += 6
        assert not views.update("phone", "one")
        assert timer.cancelled() and views._timer.when() == 124
        assert not views.update("phone", "two")
        now += 6
        assert not views.update("phone", "two")
        now = 124
        views._expire()
        assert views.active and views._timer.when() == 130 and changes == [True]
        now = 130
        views._expire()
        assert not views.active and views._timer is None and changes == [True, False]
        for key in range(64):
            views.update("phone", str(key))
        with denied("unavailable"):
            views.update("phone", "overflow")
        assert not views.update("phone", "0")
        views.update("phone", "0", leave=True)
        assert not views.update("phone", "replacement")
        timer = views._timer
        views.close()
        assert timer.cancelled() and views._timer is None and not views.active
    finally:
        views.close()
        loop.close()


def test_foreground_state_requires_a_current_full_mode_grant(host):
    from _leapmore_service.app_models import VehicleViews

    view = str(uuid4())
    host.app_views = VehicleViews(lambda: pytest.fail("unexpected foreground registration"))
    host.authorizations["history"] = [Binding(REF, "sync", SCOPES, host, history_only=True)]
    host.authorizations["no-state"] = [Binding(REF, "none", frozenset({"control"}), host)]
    for key in ("view_id", "end_view"):
        for token, error in (("revoked", "unauthorized"), ("history", "forbidden"), ("no-state", "forbidden")):
            with denied(error):
                host.call("state", {key: view}, token)
        with denied("vehicle_unavailable"):
            host.call("state", {"vehicle_ref": "other", key: view})
        with denied("invalid_format"):
            host.call("state", {key: "not-a-uuid"})
    for params in ({"view_id": view, "end_view": view}, {"refresh": True, "end_view": view}):
        with denied("invalid_format"):
            host.call("state", params)
    host._rate_limited_until = float("inf")
    with denied("rate_limited"):
        host.call("state", {"view_id": view})
    host._rate_limited_until = 0
    host.client.cars.clear()
    with denied("vehicle_unavailable"):
        host.call("state", {"view_id": view})
    assert not host.app_views.active and not host.refreshes


def test_view_refresh_and_release_are_scoped_to_each_phone(host):
    from _leapmore_service.app_models import VehicleViews

    async def run():
        changes = []
        host.app_views = VehicleViews(lambda: changes.append(host.app_views.active))
        host.authorizations["second"] = [Binding(REF, "two", frozenset({"state"}), host)]
        view = str(uuid4())

        async def state(token=TOKEN, **params):
            return await host.service.handle("state", {**BODY, **params}, token)

        try:
            host.app_received_at -= 60_000
            await state()
            assert not host.app_views.active and not host.refreshes
            await state(view_id=view)
            assert host.app_views.active and host.refreshes == 1
            host.app_received_at = now_ms()
            await state(view_id=view)
            await state("second", view_id=view)
            assert changes == [True] and host.refreshes == 1
            await state(view_id=view, refresh=True)
            assert host.refreshes == 2
            # No active-view request can reset a cooldown. Leaving is local
            # and remains possible while the cloud is rate limited.
            host._rate_limited_until = float("inf")
            before = list(host.client.calls)
            assert await state(end_view=view) == {"ended": True}
            assert host.app_views.active and changes == [True]
            await state("second", end_view=view)
            assert not host.app_views.active and changes == [True, False]
            assert host.client.calls == before
            host._rate_limited_until = 0
            await state(view_id=view)
            assert not host.app_views.active
            await state(view_id=str(uuid4()))
            assert host.app_views.active and changes == [True, False, True]
        finally:
            host.app_views.close()

    asyncio.run(run())


@pytest.mark.parametrize("leave", [True, False])
def test_slow_foreground_authorization_cannot_reopen_a_departed_or_revoked_view(host, leave):
    from _leapmore_service.app_models import VehicleViews

    async def run():
        host.app_views = VehicleViews(lambda: pytest.fail("late foreground registration"))
        entered, resume = asyncio.Event(), asyncio.Event()

        async def slow_grants():
            entered.set()
            await resume.wait()
            return host.client.cars

        host.async_app_vehicles = slow_grants
        view = str(uuid4())
        pending = asyncio.create_task(host.service.handle("state", {**BODY, "view_id": view}, TOKEN))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            if leave:
                await asyncio.wait_for(host.service.handle("state", {**BODY, "end_view": view}, TOKEN), 2)
            else:
                host.authorizations.clear()
        finally:
            resume.set()
        if leave:
            await pending
        else:
            with denied("unauthorized"):
                await pending
        assert not host.refreshes and not host.app_views.active

    asyncio.run(run())


def test_powertrain_setting_requires_current_grant_and_matching_preference(host):
    saved = ["auto"]
    host.energy_pref = lambda: saved[-1]
    host.set_powertrain = saved.append
    args = {"preference": "bev", "expected": "auto"}
    assert host.call("settings/powertrain", args) == {"preference": "bev"}
    assert host.call("vehicles")[0]["declaredPowertrain"] == "bev"
    for change in ({"preference": "reev"}, {"preference": "typo"}, {"vin": VIN}):
        with pytest.raises(AppError):
            host.call("settings/powertrain", {**args, **change})
    host.allow("state", "mileage")
    assert not host.call("vehicles")[0]["powertrainWritable"]
    with pytest.raises(AppError):
        host.call("settings/powertrain", {"preference": "reev", "expected": "bev"})
    assert saved == ["auto", "bev"]
