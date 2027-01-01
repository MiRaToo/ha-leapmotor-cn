"""Read-only mobile reports with isolated synthetic vehicles and devices."""
import asyncio
from dataclasses import replace
from datetime import timedelta
import json
import time

import pytest

from test_app_service import AppError, Binding, Host, REF, SCOPES, TOKEN, VIN, denied
from test_app_phone_keys import Lab
from _leapmore_service.app_models import now_ms
from _leapmore_service import app_diagnostics as diagnostics


def test_summary_is_read_only_and_bounded(tmp_path):
    host = Host(tmp_path)
    host.update_interval = timedelta(seconds=6)
    host.record_problem = "private free text"
    host.sampling = {"gaps": 3, "last_at": now_ms()}
    host.app_recording_enabled = True
    host.app_collecting = True
    host.call("bluetooth/status")
    for _ in range(6):
        host.call("state")
    host.client.calls.clear()
    before = host.refreshes
    data = host.call("diagnostics/summary")
    assert data["version"] == 1 and data["check"] == "ok" and not data["historyOnly"]
    assert data["recording"]["gapCount"] == 3 and data["recording"]["problem"] == "unavailable"
    assert data["polling"]["intervalSeconds"] == 6 and data["polling"]["receivedAt"] == host.app_received_at
    assert data["bluetooth"]["doorAllowed"] and not data["bluetooth"]["installationRegistered"]
    assert sorted(row["kind"] for row in data["recent"]) == ["eligibility", "state", "state"]
    assert host.client.calls == ["grants"] and host.refreshes == before
    for secret in (VIN, TOKEN, "HA_PIN", "private free text", "rightList", "latitude", "vehicleId", "password"):
        assert secret not in json.dumps(data)
    with denied("invalid_format"):
        host.call("diagnostics/summary", {"extra": "debug"})
    with denied("vehicle_unavailable"):
        host.call("diagnostics/summary", {"vehicle_ref": "another"})
    with denied("unauthorized"):
        host.call("diagnostics/summary", token="unknown")
    host._rate_limited_until = time.time() + 60
    data = host.call("diagnostics/summary")
    assert data["check"] == "rate_limited" and "polling" not in data and "bluetooth" not in data
    assert host.client.calls == ["grants"]


def test_history_isolated_from_vehicle_and_other_handsets(tmp_path, monkeypatch):
    host = Host(tmp_path)
    host.call("state")
    host.authorizations["other"] = [Binding(REF, "another", SCOPES, host)]
    assert not host.call("diagnostics/summary", token="other")["recent"]
    original = host.authorizations[TOKEN]
    host.authorizations[TOKEN] = [replace(original[0], history_only=True)]
    with pytest.raises(AppError):
        host.call("history/trips/list", {"extra": "raw-private-text"})
    restricted = host.call("diagnostics/summary")
    assert restricted["historyOnly"] and "recording" in restricted
    assert "polling" not in restricted and "bluetooth" not in restricted
    assert [row["kind"] for row in restricted["recent"]] == ["history"]
    assert "raw-private-text" not in json.dumps(restricted)
    host.allow("state")
    assert set(host.call("diagnostics/summary")) == {"version", "at", "check", "recent", "historyOnly", "polling"}
    host.authorizations[TOKEN] = original
    assert [r["kind"] for r in host.call("diagnostics/summary")["recent"]] == ["state"]
    monkeypatch.setattr(diagnostics, "now_ms", lambda: now_ms() + 86_401_000)
    assert not host.call("diagnostics/summary")["recent"]


def test_diagnostics_rechecks_device_after_waiting_for_profile(tmp_path):
    host = Host(tmp_path)
    def revoke():
        host.authorizations.clear()
        return host.client.cars
    host.client.get_vehicle_list = revoke
    with denied("unauthorized"):
        host.call("diagnostics/summary")


@pytest.mark.parametrize("problem", ["", "bluetooth_address", "delivery_unknown"])
def test_only_safe_backend_stages_and_results_cross_transport(tmp_path, problem):
    async def run():
        lab = Lab(tmp_path)
        receipt = await lab.approve("enroll")
        request = lab.phone.request(receipt)
        if problem:
            async def fail(*_, before_send=None, recovery=None):
                if before_send:
                    await before_send()
                raise AppError(problem)
            if problem == "bluetooth_address":
                lab.provider.prepare = fail
            else:
                lab.provider.enroll = fail
            with denied(problem):
                await lab.call("complete", request)
        else:
            await lab.call("complete", request)
        report = await lab.service.handle("diagnostics/summary", {"vehicle_ref": REF}, TOKEN)
        assert "recording" not in report and report["bluetooth"]["installationRegistered"]
        delivery = next(row for row in report["recent"] if row["kind"] == "delivery")
        assert delivery["purpose"] == "enroll" and delivery["result"] == (problem or "ok")
        assert delivery["stage"] == {"": "response", "bluetooth_address": "configuration",
                                     "delivery_unknown": "issue"}[problem]
        assert all(0 <= step["ms"] <= delivery["ms"] for step in delivery["steps"])
        for value in (VIN, TOKEN, lab.phone.key, receipt["receipt_id"], receipt["request_id"],
                      receipt["grant_id"], request["signature"], "simulation", "sealed", "activation"):
            assert value not in json.dumps(report)
    asyncio.run(run())
