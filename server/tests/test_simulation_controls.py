"""Exercise the real standalone device grants, journal, control and readback paths offline."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import secrets
import time
from uuid import uuid4

import pytest

from server.leap.app_models import AppError, COMMANDS, now_ms
from server.runtime import Runtime
from server.simulation import FakeClient, SAMPLE_PIN, sample_frame
from server.storage import Config


DESTINATION = {"name": "测试目的地", "address": "模拟地址", "lat": 30, "lon": 115}
PREPARATION = {
    "seat_setting": {"enable": True, "isHeat": True, "left_front": "2", "right_rear": "13"},
    "air_condition": {"enable": True, "operate": "manual", "temperature": "22", "mode": "cold",
                      "circle": "out", "windlevel": "4"},
    "steeringWheelHeatCtrl": {"enable": True, "value": "2"},
    "rearMirrorHeating": {"enable": True, "value": "2"},
}
SAVE_PLAN = {"action": "save", "time": "07:30", "days": [1, 3, 5],
             "preset": {"name": "Work", "content": PREPARATION}}
EXAMPLES = [
    {"kind": "lock", "locked": False}, {"kind": "find"}, {"kind": "trunk", "open": True},
    {"kind": "window", "position": "vent"}, {"kind": "shade", "open": True},
    {"kind": "climate", "mode": "heat", "on": True, "temp": 23.5, "fan": 3, "checkMode": True},
    {"kind": "seat", "feature": "seat", "level": 2, "position": "driver"},
    {"kind": "cabinHeat", "feature": "steeringHeat", "on": True},
    {"kind": "navigation", "destination": DESTINATION},
    {"kind": "prepare", "content": PREPARATION}, {"kind": "prepareSchedule", "edit": SAVE_PLAN},
    {"kind": "preheat", "edit": {"enabled": True, "start": "07:00", "days": [1, 3]}},
    {"kind": "charge", "plan": {"limit": 85, "enabled": True, "days": [0, 6]}},
    {"kind": "unlockChargeConnector"}, {"kind": "stopCharge"},
    {"kind": "sentry", "on": True, "onlyWhenParkedOff": True},
]
COMMAND = {c["kind"]: c for c in EXAMPLES}


class Phone:
    def __init__(self, rt, car, token):
        self.rt, self.car, self.token = rt, car, token
        self.client = rt.account.client

    async def call(self, operation, **params):
        return await self.rt.service.handle(operation, {"vehicle_ref": self.car.ref, **params}, self.token)

    async def submit(self, command, **options):
        return await self.call("control/submit", command=command, **{
            "vin": self.car.vin, "pin": SAMPLE_PIN, "request_id": str(uuid4()),
            "expires_at": now_ms() + 50_000, **options})

    async def denied(self, command, error, **options):
        count = len(self.client.sent)
        with pytest.raises(AppError) as exc:
            await self.submit(command, **options)
        assert exc.value.code == error
        assert len(self.client.sent) == count and not self.client.session.operate_pwd

    async def accepted(self, command, code):
        count = len(self.client.sent)
        receipt = await self.submit(command)
        assert receipt["commandId"] == (None if code == 480 else code)
        assert receipt["vehicleId"] == self.car.ref and receipt["vin"] == self.car.vin
        assert self.client.sent[count:] == [(self.car.vin, code)]
        assert not self.client.session.operate_pwd
        assert await self.call("control/status", request_id=receipt["msgId"]) == "confirmed"
        return receipt

    async def changed(self, command, code, **expected):
        receipt = await self.accepted(command, code)
        state = await self.call("state", refresh=True)
        assert state["reportedAt"] >= receipt["sentAt"]
        assert {key: state[key] for key in expected} == expected
        assert any(receipt["before"][key] != value for key, value in expected.items())
        return state


@asynccontextmanager
async def simulation(path, *, owner=False, commute=False):
    cfg = Config(path / "simulation", secrets.token_bytes(32), secrets.token_urlsafe(32),
                 simulation=True, scenario="commute" if commute else "demo")
    rt = Runtime(cfg)
    try:
        client = rt.account.client
        assert isinstance(client, FakeClient)
        if owner:
            client.vehicles[0] = replace(client.vehicles[0], source="owner")
        await rt.start(polling=False)
        assert not rt.problem
        grants = {ref: ["state", "mileage", "location", "control"] for ref in rt.vehicles}
        invitation = await rt.admin("invite", {"grants": grants})
        token = rt.db.pair({"code": invitation["code"], "device_id": str(uuid4())})["token"]
        yield [Phone(rt, c, token) for c in rt.vehicles.values()]
    finally:
        await rt.close()


def test_standalone_foreground_interval_is_per_car_and_retains_trip_cadence(tmp_path):
    async def run():
        async with simulation(tmp_path) as (one, two):
            for phone in (one, two):
                await phone.call("state")
            parked = one.rt.config.parked_seconds
            view = str(uuid4())
            assert one.car.interval() == two.car.interval() == parked
            await one.call("state", view_id=view)
            assert one.car.interval() == 6 and two.car.interval() == parked
            await one.call("state", end_view=view)
            assert one.car.interval() == parked
            assert one.car._next == pytest.approx(one.car._completed + parked, abs=0.01)
            await two.call("state", view_id=view)
            assert one.car.interval() == parked and two.car.interval() == 6
            two.client.frames[two.car.vin] = sample_frame(two.car.vin, driving=True)
            await two.call("state", refresh=True)
            await two.call("state", end_view=view)
            assert not two.car.app_views.active and two.car.interval() == two.rt.config.driving_seconds
            assert one.car.interval() == parked and one.car.app_collecting and two.car.app_collecting
    asyncio.run(run())


def test_standalone_checks_sleeping_vehicle_at_submission(tmp_path):
    async def run():
        async with simulation(tmp_path) as (phone, other):
            at = int(time.time()) - 7200
            vin = phone.car.vin
            polls = []

            def sleeping_car(selected):
                assert selected == vin
                polls.append(selected)
                # Parse a new response to each successful request, with the same timestamp.
                return sample_frame(vin, at)

            phone.client.get_car_state = sleeping_car
            first = await phone.call("state", refresh=True)
            assert first["freshness"] == "stale"
            receipt = await phone.accepted(COMMAND["find"], 120)
            assert receipt["before"]["reportedAt"] == first["reportedAt"]
            assert receipt["before"]["freshness"] == "stale"
            assert polls == [vin, vin]
            await phone.denied(COMMAND["lock"], "pin_rejected", pin="000000")
            assert polls == [vin, vin, vin]
            assert len(phone.client.sent) == 1
    asyncio.run(run())


def test_body_controls_and_receipt_only_actions_do_not_move_the_car(tmp_path):
    async def run():
        async with simulation(tmp_path) as (phone, other):
            await phone.changed(COMMAND["lock"], 110, locked=False)
            await phone.changed(COMMAND["trunk"], 130, trunkOpen=True)
            for position, percent in (("vent", 20), ("half", 50), ("closed", 0)):
                await phone.changed({"kind": "window", "position": position}, 230,
                                    windowOpen=bool(percent), windowPercent=[percent] * 4)
            await phone.changed(COMMAND["shade"], 240, sunshadeOpen=True, sunshadePercent=100)
            before = await phone.changed({"kind": "shade", "open": False}, 240, sunshadeOpen=False, sunshadePercent=0)
            await phone.accepted(COMMAND["navigation"], 180)
            await phone.accepted(COMMAND["find"], 120)
            after = await phone.call("state", refresh=True)
            assert all(after[k] == before[k] for k in ("latitude", "longitude", "odometer"))
            independent = await other.call("state", refresh=True)
            assert independent["locked"] and not independent["trunkOpen"]
            assert not after["locked"] and after["trunkOpen"]
    asyncio.run(run())


def test_climate_seats_and_immediate_preparation(tmp_path):
    async def run():
        async with simulation(tmp_path) as (phone, other):
            await phone.changed(COMMAND["climate"], 170, climateTempC=23.5, climateFan=3,
                                climateOn=True, climateMode="heat")
            await phone.changed({**COMMAND["climate"], "temp": 20, "mode": "vent"}, 170, climateMode="vent")
            await phone.changed({**COMMAND["climate"], "on": False}, 170, climateOn=False)
            await phone.changed(COMMAND["seat"], 301, seatHeat=2, seatVent=0)
            await phone.changed({**COMMAND["seat"], "feature": "vent"}, 370, seatHeat=0, seatVent=2)
            await phone.changed(COMMAND["cabinHeat"], 320, steeringHeat=True)
            await phone.changed({**COMMAND["cabinHeat"], "on": False}, 320, steeringHeat=False)
            state = await phone.changed(COMMAND["prepare"], 360, steeringHeat=True, mirrorHeat=True,
                                        seatVent=0, seatHeat=2, climateTempC=22, climateMode="cool", climateFan=4)
            assert state["seatLevels"]["rearRight"] == {"heat": 0, "vent": 3}
            state = await phone.changed({**COMMAND["cabinHeat"], "feature": "mirrorHeat", "on": False},
                                        440, mirrorHeat=False)
            assert state["steeringHeat"] is True
            assert (await other.call("state", refresh=True))["seatLevels"]["rearRight"]["vent"] == 0
    asyncio.run(run())


def test_per_vehicle_schedules_mutate_only_on_valid_submissions(tmp_path):
    async def run():
        async with simulation(tmp_path) as (phone, other):
            preheat = await phone.accepted(COMMAND["preheat"], 161)
            old = preheat["preheatTarget"]
            assert await phone.call("plans/preheat") == [old]
            assert old["start"] == "07:00" and old["days"] == [1, 3] and old["enabled"]
            edit = {"enabled": False, "start": "09:30", "days": [2], "previous": old}
            result = await phone.accepted({"kind": "preheat", "edit": edit}, 161)
            assert result["preheatTarget"]["id"] == old["id"]
            assert await phone.call("plans/preheat") == [result["preheatTarget"]]
            await phone.denied({"kind": "preheat", "edit": edit}, "conflict")

            receipt = await phone.accepted(COMMAND["prepareSchedule"], 361)
            target = receipt["preparationTarget"]["target"]
            initial = await phone.call("plans/preparation")
            assert initial == [target] and target["datacontent"] == PREPARATION
            initial[0]["datacontent"]["air_condition"]["temperature"] = "30"
            assert await phone.call("plans/preparation") == [target]
            assert not (await phone.call("state", refresh=True))["climateOn"]
            toggle = {"kind": "prepareSchedule", "edit": {"action": "toggle", "previous": target}}
            disabled = (await phone.accepted(toggle, 361))["preparationTarget"]["target"]
            assert not disabled["enable"] and await phone.call("plans/preparation") == [disabled]
            await phone.denied(toggle, "conflict")
            delete = {"kind": "prepareSchedule", "edit": {"action": "delete", "previous": disabled}}
            assert (await phone.accepted(delete, 361))["preparationTarget"]["target"] is None
            assert await phone.call("plans/preparation") == []
            assert await other.call("plans/preparation") == await other.call("plans/preheat") == []

            await phone.changed({"kind": "charge", "health": True}, 480, healthCharging=True)
            await phone.denied(COMMAND["charge"], "conflict")
            await phone.changed({"kind": "charge", "health": False}, 480, healthCharging=False)
            receipt = await phone.accepted(COMMAND["charge"], 190)
            assert await phone.call("control/charge-plan", before=receipt["plan"], patch=receipt["planPatch"])
            await phone.accepted({"kind": "charge", "plan": {"start": "21:30", "end": "06:30"}}, 190)
            assert await phone.call("plans/charge") == {
                "percent": 85, "enabled": True, "days": [0, 6], "beginTime": "21:30", "endTime": "06:30"}
            assert (await other.call("plans/charge"))["percent"] == 90
    asyncio.run(run())


@pytest.mark.parametrize("commute", [False, True])
def test_stop_charge_then_unlock_ac_connector(tmp_path, commute):
    async def run():
        async with simulation(tmp_path, commute=commute) as (phone, _):
            await phone.denied(COMMAND["stopCharge"], "stale_state")
            await phone.denied(COMMAND["unlockChargeConnector"], "stale_state")
            if commute:
                phone.client.started = time.time() - 44_000
            else:
                phone.client.frames[phone.car.vin] = sample_frame(phone.car.vin, charging=True)
            await phone.denied(COMMAND["unlockChargeConnector"], "stale_state")
            stopped = await phone.changed(COMMAND["stopCharge"], 193, charging="done", chargeStatusCode=2,
                                          chargingPowerKw=None, chargeConnectorLocked=True)
            await phone.denied(COMMAND["stopCharge"], "stale_state")
            unlocked = await phone.changed(COMMAND["unlockChargeConnector"], 192,
                                           chargeConnectorLocked=False, chargeType="ac")
            assert stopped["soc"] == unlocked["soc"]
            await phone.denied(COMMAND["unlockChargeConnector"], "stale_state")
            if commute:
                phone.client.started -= 86_400
                # Shift the recorded stop by the same day to simulate tomorrow's clock.
                stop, unlock = phone.client.stopped[phone.car.vin]
                phone.client.stopped[phone.car.vin] = stop - 86_400, unlock
                next_day = await phone.call("state", refresh=True)
                assert next_day["charging"] == "charging" and next_day["chargeConnectorLocked"] is True
            else:
                phone.client.frames[phone.car.vin] = sample_frame(
                    phone.car.vin, extra={"1197": 1, "94": 1, "1149": 2})
                await phone.denied(COMMAND["unlockChargeConnector"], "stale_state")
    asyncio.run(run())


@pytest.mark.parametrize("owner", [False, True])
def test_charge_telemetry_and_history_are_independent_of_appointment_access(tmp_path, owner):
    async def no_plan(phone):
        with pytest.raises(AppError, match="^forbidden$"):
            await phone.call("plans/charge")
        with pytest.raises(AppError, match="^forbidden$"):
            await phone.call("control/charge-plan", before={}, patch={"limit": 85})
        await phone.denied(COMMAND["charge"], "forbidden")

    async def run():
        async with simulation(tmp_path, owner=owner) as (phone, _):
            car, rt, client = phone.car, phone.rt, phone.client
            invite = await rt.admin("invite", {"grants": {car.ref: ["state", "mileage", "control"]}})
            records = rt.db.pair({"code": invite["code"], "device_id": str(uuid4()), "purpose": "history"})
            history = Phone(rt, car, records["token"])
            assert (await phone.call("plans/charge"))["percent"] == 90
            await no_plan(history)
            with pytest.raises(AppError, match="^forbidden$"):
                await history.call("state")
            previous = await history.call("history/charging/history", vin=car.vin)
            assert previous["sessions"]
            assert all("position" not in row for row in previous["sessions"])

            vehicle = client.vehicles[0]
            client.vehicles[0] = replace(vehicle, raw={**vehicle.raw, "rightList": "110,193,480"})
            client.frames[car.vin] = sample_frame(car.vin, charging=True)
            frame = await phone.call("state", refresh=True)
            assert frame["charging"] == "charging" and frame["chargeType"] == "ac"
            assert frame["controlAllowed"] and frame["chargingPowerKw"] == pytest.approx(6.48)
            features = {c["key"]: c for c in await phone.call("capabilities")}
            assert features["lock"]["status"] == "available" and features["charge"]["reason"] == "forbidden"
            await no_plan(phone)
            await no_plan(history)
            for device in (phone, history):
                sessions = (await device.call("history/charging/history", vin=car.vin))["sessions"]
                if device is history:
                    assert all("position" not in row for row in sessions)
                else:
                    assert any(row.get("position") for row in sessions if not row["active"])
                completed = [{k: v for k, v in row.items() if k != "position"}
                             for row in sessions if not row["active"]]
                assert completed == previous["sessions"]
                assert [row["peak_kw"] for row in sessions if row["active"]] == [pytest.approx(6.48)]
            assert not client.sent and client.plans[car.vin]["percent"] == 90
            health = {"kind": "charge", "health": True}
            await history.denied(health, "forbidden")
            await phone.changed(health, 480, healthCharging=True)
            assert client.plans[car.vin]["percent"] == 90
    asyncio.run(run())


def test_all_sixteen_commands_require_parked_state_and_sentry_requires_owner(tmp_path):
    async def run():
        assert set(COMMAND) == set(COMMANDS) and len(EXAMPLES) == 16
        async with simulation(tmp_path, owner=True) as (owner, shared):
            owner.client.frames[owner.car.vin] = sample_frame(owner.car.vin, driving=True)
            for command in EXAMPLES:
                await owner.denied(command, "stale_state")
            assert not owner.client.sent
            owner.client.frames.clear()
            await shared.denied(COMMAND["sentry"], "forbidden")
            await owner.changed(COMMAND["sentry"], 400, sentry=True)
            await owner.denied(COMMAND["sentry"], "stale_state")
            await owner.changed({"kind": "sentry", "on": False}, 400, sentry=False)
    asyncio.run(run())


def test_restricted_control_and_nested_modules_never_change_frames(tmp_path):
    async def run():
        async with simulation(tmp_path) as (phone, other):
            before = await phone.call("state", refresh=True)
            await phone.denied(COMMAND["lock"], "pin_rejected", pin="000000")
            await phone.denied(COMMAND["lock"], "expired", expires_at=now_ms() - 1)
            await phone.denied(COMMAND["lock"], "vehicle_unavailable", vin=other.car.vin)
            await phone.denied({"kind": "window", "position": "full"}, "unsupported")
            await phone.denied({**COMMAND["seat"], "position": "thirdLeft"}, "forbidden")
            await phone.denied({**COMMAND["climate"], "mode": "auto", "temperatureOnly": True,
                                "checkMode": False}, "stale_state")
            phone.client.frames[phone.car.vin] = sample_frame(phone.car.vin, time.time() - 3600, driving=True)
            await phone.denied(COMMAND["lock"], "stale_state")
            phone.client.frames.clear()
            vehicle = phone.client.vehicles[0]
            phone.client.vehicles[0] = replace(vehicle, raw={**vehicle.raw, "rightList": "360,361,180",
                                                           "moduleRights": "200,400"})
            for kind in ("prepare", "prepareSchedule", "navigation", "lock"):
                await phone.denied(COMMAND[kind], "forbidden")
            assert not phone.client.appointments
            assert (await phone.call("state", refresh=True))["locked"] == before["locked"]
            assert not phone.client.sent
    asyncio.run(run())
