"""Local fake vehicles. This class deliberately has no cloud transport or fallback."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta
import time
from uuid import uuid4

from .leap.api import Session, Vehicle, parse_car_state
from .leap.app_models import CST, CONTROL_CODES, SEATS

SAMPLE_VIN = "TEST0000000000001"
SAMPLE_PIN = "246810"
WINDOW_SIGNALS = ("644", "865", "645", "866")


def sample_vehicle(number=1):
    bits = ["6", "12", "21", "22", "30", "31", "32", "42", "43", "50", "60", "67", "88", "89"]
    return Vehicle(
        vin=f"TEST{number:013}", car_id=f"test-{number}", car_type="C10", nick_name=f"模拟车 {number}",
        series_name="C10 纯电", source="shared", abilities=bits,
        raw={"year": 2025, "moduleRights": "200,300,400", "rightList": ",".join(sorted(CONTROL_CODES)),
             "abilities": bits, "seatLayout": 0, "expireTime": 0},
    )


def sample_frame(vin=SAMPLE_VIN, at=None, *, driving=False, charging=False, step=0, odo=1200,
                 soc=70, extra=None):
    stamp = int((at if at is not None else time.time()) * 1000)
    raw = {
        "sts": stamp, "2": 116.391 + 0.0012 * step, "3": 39.907 + 0.0008 * step,
        "1204": soc, "100003": soc, "2188": 341, "1318": odo, "1319": 42 if driving else 0,
        "1010": 3 if driving else 0, "1258": int(driving), "47": int(charging),
        "1149": 1 if charging else 0, "1197": 0, "1177": 360, "1178": 18 if charging else 0,
        "1182": 20, "1186": 0, "1298": 1, "1281": 0, "1349": 21, "1938": 0, "2183": 23,
        "1941": 2, "3713": 1, "1724": 0, "1944": 0, "49": 0, "50": 0, "1816": 0,
        "48": 0, "94": int(charging), "3636": 0,
        **{pair[1]: 0 for _, _, row, heat, vent in SEATS.values() if row <= 2 for pair in (heat, vent) if pair},
        **{key: 0 for key in WINDOW_SIGNALS},
        **{str(i): 0 for i in range(1693, 1697)},
        **{str(i): 242 for i in (2646, 2653, 2660, 2667)}, **(extra or {}),
    }
    return parse_car_state({"code": 0, "data": {"vin": vin, "signalMap": raw, "collectTime": stamp}})


def demo_drive(vin, now):
    """Seed one completed drive and one AC charge through the production recorder."""
    for step in range(9):
        yield sample_frame(vin, now - 4500 + step * 60, step=step, driving=step < 7,
                           odo=1196 + min(step, 6) * 0.6, soc=68 - min(step, 6) / 6)
    # Keep the parked odometer still across both HA and standalone confirmation windows.
    for ago in (3820, 3620):
        yield sample_frame(vin, now - ago, step=8, odo=1199.6, soc=67)
    for step in range(8):
        yield sample_frame(vin, now - 3400 + step * 240, step=8, odo=1200, charging=step < 6,
                           soc=67 + min(step, 6) * 0.5)
    for ago in range(1440, 0, -300):
        yield sample_frame(vin, now - ago, step=8)


def commute_frame(vin, started, now, changes=None, *, stopped=None):
    """Repeat two one-hour trips and an AC charge per day, with no backfilling on wake."""
    elapsed = max(0, now - started)
    days, second = divmod(elapsed, 86400)
    first = max(0, min(3600, second - 1200))
    second_trip = max(0, min(3600, second - 37_200))
    charge = max(0, min(3600, second - 43_200))
    driving = 1200 <= second < 4800 or 37_200 <= second < 40_800
    plugged = 43_200 <= second < 46_800
    stopped_today = stopped is not None and (stopped[0] - started) // 86400 == days and stopped[0] <= now
    if stopped_today:
        charge = min(charge, max(0, (stopped[0] - started) % 86400 - 43_200))
    charging = plugged and not stopped_today
    distance = (first + second_trip) * 42 / 3600
    # The continuous state clock, including during a pause, lets tests detect missing samples.
    soc = round(90 - distance * 0.23 + charge * 19.32 / 3600, 2)
    frame = {"2188": int(soc * 4.8), **(changes or {})}
    if plugged and stopped_today:
        frame.update({"47": 1, "1149": 2, "94": int(not stopped[1])})
    return sample_frame(vin, now, driving=driving, charging=charging, step=(first - second_trip) / 15,
                        odo=round(1200 + days * 84 + distance, 2), soc=soc, extra=frame)


def _seat(remote, vent, level):
    _, _, _, heating, ventilation = next(row for row in SEATS.values() if row[0] == remote)
    active, inactive = (ventilation, heating) if vent else (heating, ventilation)
    patch = {active[1]: level}
    if level and inactive:
        patch[inactive[1]] = 0
    return patch


def _climate(state):
    manual = state["operate"] == "manual"
    mode = {"cold": 1, "hot": 3, "nohotcold": 4}.get(state["mode"], 0) if manual else 0
    return {"1938": int(state["operate"] != "off"), "2183": float(state["temperature"]),
            "1941": int(state["windlevel"]), "3713": mode}


def _prepare(content):
    patch = {}
    if air := content.get("air_condition"):
        patch.update(_climate(air))
    if seats := content.get("seat_setting"):
        for remote, preset, *_ in SEATS.values():
            if value := int(seats.get(preset, 0)):
                patch.update(_seat(remote, value > 10, value % 10))
    if "steeringWheelHeatCtrl" in content:
        patch["1816"] = 1
    if "rearMirrorHeating" in content:
        patch.update({"49": 1, "50": 1})
    # A destination must not change the simulated car's current GPS position.
    return patch


class FakeClient:
    def __init__(self, vehicles=None, *, started=None):
        self.started = started
        self.session = Session(account_id="simulation", user_id="simulation", device_id="simulator")
        self.vehicles = vehicles if vehicles is not None else [sample_vehicle(), sample_vehicle(2)]
        self.frames = {}
        self.changes = {}
        self.sent = []
        self.plans = {}
        self.appointments = {}
        self.stopped = {}
        self.receipts = set()

    def get_vehicle_list(self):
        return list(self.vehicles)

    def get_car_state(self, vin):
        if vin in self.frames:
            return self.frames[vin]
        if self.started is not None:
            return commute_frame(vin, self.started, time.time(), self.changes.get(vin),
                                 stopped=self.stopped.get(vin))
        return sample_frame(vin, extra=self.changes.get(vin), step=8)

    def get_car_config(self, vin):
        plan = self.plans.setdefault(vin, {"isEnable": 0, "beginTime": "23:00", "endTime": "07:00",
                                           "percent": 90, "cycles": "1,2,3,4,5,6,7", "recharge": 0,
                                           "circulation": 1})
        return {"code": 0, "data": {"config": {"3": dict(plan)}}}

    def get_preheat_schedule(self, vin):
        return {"code": 0, "data": deepcopy(self.appointments.get((vin, 161), {"controls": []}))}

    def get_preparation_schedule(self, vin):
        return {"code": 0, "data": deepcopy(self.appointments.get((vin, 361), {"controls": []}))}

    def verify_operate_pwd(self, vin):
        return {"code": 0 if self.session.operate_pwd == SAMPLE_PIN else 4}

    def remote_control(self, vin, cmd_id, state, *, before_send):
        verification = self.verify_operate_pwd(vin)
        before_send(verification)
        if verification["code"] != 0:
            return verification
        current = {}
        value = state.get("value") if isinstance(state, dict) else state
        if cmd_id == 110:
            current["1298"] = int(value == "lock")
        elif cmd_id == 130:
            current["1281"] = int(value == "true")
        elif cmd_id in (161, 361):
            self.appointments[vin, cmd_id] = deepcopy(state)
        elif cmd_id == 170:
            current = _climate(state)
        elif cmd_id == 230:
            percent = {"0": 0, "10": 0, "2": 20, "8": 20, "20": 20, "5": 50}[value]
            for i, signal in enumerate(WINDOW_SIGNALS):
                current[signal] = percent
                current[str(1693 + i)] = int(percent > 0)
        elif cmd_id == 240:
            current["1724"] = 100 if value == "10" else 0
        elif cmd_id in (301, 370):
            current = _seat(state["position"], cmd_id == 370, int(state["level"]))
        elif cmd_id == 320:
            current["1816"] = int(state["level"] == "2")
        elif cmd_id == 360:
            current = _prepare(state)
        elif cmd_id == 400:
            current["3636"] = int(value == "on")
        elif cmd_id == 440:
            current["49"] = current["50"] = int(value == "2")
        elif cmd_id == 190:
            keys = {"chargeEnable": "isEnable", "chargesoc": "percent",
                    "starttime": "beginTime", "endtime": "endTime"}
            self.plans.setdefault(vin, {}).update({keys.get(k, k): v for k, v in state.items()})
        elif cmd_id == 480:
            current["48"] = int(bool(state))
        elif cmd_id in (192, 193):
            if self.started is not None and vin not in self.frames:
                # A stopped AC session must not affect the following day's charge.
                stop = time.time() if cmd_id == 193 else self.stopped[vin][0]
                self.stopped[vin] = (stop, cmd_id == 192)
            elif cmd_id == 193:
                current.update({"1149": 2, "1178": 0, "1200": 0})
            else:
                current["94"] = 0
        elif cmd_id not in (120, 180):
            return {"code": 403}
        # Find and navigation have a receipt but no observable state change.
        # Publish a new frame so the pre-command observation stays immutable.
        if current and vin in self.frames:
            stamp = int(time.time() * 1000)
            raw = {**self.frames[vin].raw, **current, "sts": stamp}
            self.frames[vin] = parse_car_state({"code": 0, "data": {
                "vin": vin, "signalMap": raw, "collectTime": stamp}})
        elif current:
            self.changes[vin] = {**self.changes.get(vin, {}), **current}
        self.sent.append((vin, cmd_id))
        receipt = uuid4().hex
        self.receipts.add((receipt, vin))
        return {"code": 0, "data": {"msgID": receipt}}

    def healthy_charging(self, vin, on, *, before_send):
        return self.remote_control(vin, 480, on, before_send=before_send)

    def query_command(self, receipt, vin):
        return {"code": 0, "data": {"status": "success" if (receipt, vin) in self.receipts else "pending"}}

    def get_lastweek_ec(self, vin, *args):
        return {"code": 0, "data": {"driverEC": 2.2, "acEC": 0.5, "otherEC": 0.2}}

    def get_charge_records(self, vin, **kwargs):
        return {"code": 0, "data": {"list": []}}

    def get_energy_rank(self, vin):
        return {"code": 0, "data": {"rankResult": {}}}

    def get_plug_energy(self, vin):
        return {"code": 0, "data": {}}

    def car_call(self, path, params):
        if "carpicture" in path:
            return {"code": 100}
        today = datetime.now(CST).date()
        rows = [{"day": (today - timedelta(days=i)).isoformat(), "accumulatedMileage": 15.8}
                for i in range(31)]
        return {"code": 0, "data": {"detail": rows, "totalmileage": 1200, "totalEnergy": 182}}

    def get_chassis_picture(self, vin):
        return {"code": 100}

    def get_car_picture(self, vin):
        return {"code": 100}
