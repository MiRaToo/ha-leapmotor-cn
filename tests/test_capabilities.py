import ast
import sys,time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"custom_components/leapmotor"))
from capabilities import capability_view,pending_commands


def test_partial_closed_signals_cannot_confirm_windows_or_mirrors():
    from api_client import CarState
    from capabilities import control_values
    values = control_values(CarState(signals={"window_state_1": 0, "mirror_heat_left": 0}))
    assert values["windows"] is None
    assert values["mirror_heat"] is None
    values = control_values(CarState(signals={"window_state_1": 2, "mirror_heat_right": 1}))
    assert values["windows"] is True
    assert values["mirror_heat"] is True

def states(signals,**kwargs):
    st=SimpleNamespace(collect_time=time.time()*1000,signals=signals)
    return {c["key"]:c["status"] for c in capability_view(st,**kwargs)}

def test_missing_signal_is_not_unsupported():
    assert states({})["trunk"]=="signal_missing"
    assert states({"trunk_open":0})["trunk"]=="available"

def test_known_capabilities_and_energy_type():
    s=states({"seat_heat_rear_left":0,"seat_heat_rear_right":0},abilities=["1"],energy_type="bev")
    assert s["rear_heat"]=="unsupported" and s["fuel"]=="unsupported"
    assert states({},abilities=["22"])["rear_heat"]=="signal_missing"

def test_stale_and_accepted_command_are_distinct():
    assert states({"trunk_open":0},pending=["trunk"])["trunk"]=="pending"
    assert states({"trunk_open":0},pending=["trunk"],unavailable=True)["trunk"]=="unavailable"
    assert all(c["status"]=="unavailable" for c in capability_view(None))

def test_partial_window_percent_is_missing():
    assert states({"window_percent_left_front":0})["window_percent"]=="signal_missing"

def test_confirmation_uses_actual_signal_not_optimistic_hold():
    from api_client import CarState
    st=CarState(collect_time=int(time.time()*1000),signals={"lock_status":1,"trunk_open":0,"window_state_1":0,"window_state_2":0,"window_state_3":0,"window_state_4":0})
    recall=lambda key:{"lock":True,"trunk":True,"windows":False}.get(key)
    assert pending_commands(st,recall)==["trunk"]


def test_command_confirmation_survives_expired_optimistic_override():
    from api_client import CarState,StateOverrides
    baseline=int(time.time()*1000)
    sample=baseline+121_000
    st=CarState(collect_time=sample,signals={"lock_status":0,"trunk_open":0,
        "window_state_1":2,"window_state_2":2,"window_state_3":2,"window_state_4":2,
        "window_percent_left_front":10})
    overrides=StateOverrides(grace_seconds=120)
    overrides.remember("windows",False,collect_time=baseline)
    # Display is already back to real car data after grace, but no closing confirmation arrived.
    assert overrides.recall("windows",sample) is None
    pending=pending_commands(st,overrides.recall,overrides.confirmation_pending)
    assert "windows" in pending
    # A sufficiently late sample matching the expected result confirms and clears it.
    confirmed=CarState(collect_time=baseline+240_000,signals={"lock_status":0,"trunk_open":0,
        "window_state_1":0,"window_state_2":0,"window_state_3":0,"window_state_4":0})
    assert "windows" not in pending_commands(confirmed,overrides.recall,overrides.confirmation_pending)


def test_s01_front_window_confirmation():
    from api_client import CarState
    from capabilities import control_values

    closed = CarState(signals={"window_state_1": 0, "window_state_2": 0,
                               "window_percent_left_front": 10, "window_percent_right_front": 10})
    assert control_values(closed, s01=True)["windows"] is False
    assert control_values(closed)["windows"] is True
    assert pending_commands(closed, lambda key: False if key == "windows" else None,
                            s01=True) == []
    partial = CarState(signals={"window_state_1": 0, "window_percent_left_front": 10})
    assert control_values(partial, s01=True)["windows"] is None
    opened = CarState(signals={"window_state_2": 1, "window_percent_right_front": 0})
    assert control_values(opened, s01=True)["windows"] is True
    moving = CarState(signals={"window_state_1": 0, "window_state_2": 0,
                               "window_percent_left_front": 3, "window_percent_right_front": 5})
    assert control_values(moving, s01=True)["windows"] is None


@pytest.fixture(scope="module")
def vehicle_attributes():
    """只加载传感器的真实属性方法，离线运行时无需启动 Home Assistant。"""
    path = Path(__file__).resolve().parents[1] / "custom_components/leapmotor/sensor.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "LeapmotorVehicleState")
    func = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "extra_state_attributes")
    func.decorator_list = []
    func.returns = None
    for node in ast.walk(func):
        if isinstance(node, ast.ImportFrom) and node.module == "capabilities":
            node.level = 0
    namespace = {}
    exec(compile(ast.Module(body=[func], type_ignores=[]), str(path), "exec"), namespace)
    return namespace[func.name]


@pytest.mark.parametrize("left,right,left_pos,right_pos,expected", [
    (-1, 0, 10, 10, None),
    (0, None, 10, None, None),
    (0, 0, 3, 5, None),
    (0, 0, 10, 10, False),
    (1, 0, 0, 10, True),
])
def test_s01_sensor_and_confirmation_agree(vehicle_attributes, left, right, left_pos, right_pos, expected):
    from api_client import LeapmotorClient, Session, StateOverrides, parse_t03_car_state

    signals = {"driverWindowStatus": left, "rightFrontWindowStatus": right,
               "leftFrontWindowPercent": left_pos, "rightFrontWindowPercent": right_pos}
    sample = {k: v for k, v in signals.items() if v is not None}
    st = parse_t03_car_state({"code": 0, "data": {"signalMap": sample}}, "test")
    overrides = StateOverrides()
    now = int(time.time() * 1000)
    overrides.remember("windows", False, now - 60_000)
    st.collect_time = now + 1000
    coordinator = SimpleNamespace(
        car_state=st, vin="test", client=LeapmotorClient(Session(car_type="S01", car_vin="test")),
        recall=overrides.recall, confirmation_pending=overrides.confirmation_pending,
        control_unconfirmed=lambda: [],
    )
    attrs = vehicle_attributes(SimpleNamespace(coordinator=coordinator))
    assert ("windows" in attrs["pending_commands"]) is (expected is not False)
    assert attrs["reported_windows_open"] is expected
    assert attrs["windows_open"] is expected
    assert attrs["reported_windows_percent"]["left_front"] == left_pos
    assert attrs["s01_window_commands"] == {"close": "10", "vent": "8", "half": "5", "open": "0"}


def test_ordinary_vehicle_keeps_optimistic_close(vehicle_attributes):
    from api_client import CarState, LeapmotorClient, Session

    st = CarState(signals={f"window_state_{i}": 2 for i in range(1, 5)})
    coordinator = SimpleNamespace(
        car_state=st, vin="test", client=LeapmotorClient(Session(car_type="C10", car_vin="test")),
        recall=lambda key: False if key == "windows" else None,
        confirmation_pending=lambda *args: False, control_unconfirmed=lambda: [],
    )
    attrs = vehicle_attributes(SimpleNamespace(coordinator=coordinator))
    assert attrs["reported_windows_open"] is True
    assert attrs["windows_open"] is False
    assert "s01_window_commands" not in attrs
