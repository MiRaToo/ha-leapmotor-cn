"""S01 车窗指令回归测试。仅模拟车辆，不访问网络。"""
from unittest.mock import Mock, call

import pytest

from api_client import CMD_WINDOW, LeapmotorClient, Session


@pytest.mark.parametrize("model, positions", [
    ("S01", ("10", "8", "5", "0")),
    (" s01 ", ("10", "8", "5", "0")),
    ("C10", ("0", "2", "5", "10")),
    ("B10", ("0", "2", "5", "10")),
])
def test_window_positions(model, positions):
    client = LeapmotorClient(Session(car_type=model, car_vin="test"))
    client.remote_control = Mock()
    client.windows_close()
    client.windows_vent("test")
    client.windows_half()
    client.windows_open("test")
    assert client.remote_control.call_args_list == [
        call(vin, CMD_WINDOW, {"value": position})
        for vin, position in zip(("", "test", "", "test"), positions)
    ]


def test_s01_window_explicit_value_and_other_vehicle():
    client = LeapmotorClient(Session(car_type="S01", car_vin="test"))
    client.remote_control = Mock()
    client.windows_open(value="3")
    client.windows_close("other")
    assert client.remote_control.call_args_list == [
        call("", CMD_WINDOW, {"value": "3"}),
        call("other", CMD_WINDOW, {"value": "0"}),
    ]
