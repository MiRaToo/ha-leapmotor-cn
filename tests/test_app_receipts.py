"""Synthetic, offline receipt routing, identity and no-replay checks."""
from __future__ import annotations

import asyncio
from dataclasses import replace
import json
from urllib.parse import parse_qs, urlsplit

import pytest

from test_app_service import AppService, Host, VIN, denied
from _leapmore_service import app_commands as commands


@pytest.fixture
def vehicle(tmp_path, monkeypatch):
    host = Host(tmp_path)
    host.client.session.token = "token-only-on-server"
    host.route = {"code": 0, "data": {"vin": VIN, "appRegion": "https://mock.leapmotor.cn:443/"}}
    host.client.cloud["submit"] = {"code": 0, "data": {"eventId": "cloud-only-event", "sendType": 0}}
    host.route_reads, host.regional_reads = 0, 0
    host.http_status, host.reply = 200, {"code": 0, "data": {"state": 1}}

    def route(path, params):
        assert path == "v1/vehicle/getCarRoute" and params == {"vin": VIN}
        host.route_reads += 1
        return host.route

    class Connection:
        def __init__(self, name, timeout):
            assert name == "mock.leapmotor.cn" and timeout <= 2.5
            self.status = host.http_status

        def request(self, method, path, headers):
            assert method == "GET"
            assert urlsplit(path).path == "/app/app-control-service/v3/api/appremotectl/query"
            assert parse_qs(urlsplit(path).query)["msgID"] == ["cloud-only-event"]
            assert headers["XFX-CDN-CROSS-NODE"] == "token-only-on-server"
            assert "token-only-on-server" not in path
            host.regional_reads += 1

        def getresponse(self):
            if isinstance(host.reply, Exception):
                raise host.reply
            return self

        def read(self, limit):
            assert limit <= 65537
            return json.dumps(host.reply).encode()[:limit]

        def close(self):
            pass

    monkeypatch.setattr(host.client, "global_call", route)
    monkeypatch.setattr(commands.http.client, "HTTPSConnection", Connection)
    return host


def accepted(host):
    sent = host.submit({"kind": "lock", "locked": False})
    assert sent["regionalResult"] and sent["sendType"] == "0"
    assert "cloud-only-event" not in json.dumps(sent)
    assert "token-only-on-server" not in json.dumps(sent)
    return {"request_id": sent["msgId"]}


def test_region_first_pending_is_not_acceptance_and_status_survives_restart(vehicle):
    request = accepted(vehicle)
    vehicle.reply = {"code": 0, "data": {"state": "0"}}
    assert vehicle.call("control/status", request) == "pending"
    assert ("query", "cloud-only-event") not in vehicle.client.calls
    vehicle.reply = {"result": 0, "data": 1}
    vehicle.service = AppService("test", vehicle.path, vehicle.resolve)
    assert vehicle.call("control/status", request) == "confirmed"
    assert vehicle.call("control/status", request) == "confirmed"
    assert vehicle.route_reads == 1 and vehicle.regional_reads == 2
    assert vehicle.client.calls.count("pin") == 1
    assert vehicle.client.timeout == 20


@pytest.mark.parametrize("http,reply", [
    (404, {}), (302, {}), (200, TimeoutError()), (200, {"code": 0, "data": {}}),
    (200, {"code": 0, "data": True}), (200, "x" * 65537),
])
def test_unsupported_only_falls_back_to_owner_get(vehicle, http, reply):
    request = accepted(vehicle)
    vehicle.http_status, vehicle.reply = http, reply
    vehicle.client.cloud["status"] = {"code": 0, "data": {"status": "failed"}}
    assert vehicle.call("control/status", request) == "failed"
    assert vehicle.client.calls.count(("query", "cloud-only-event")) == 1
    assert vehicle.client.calls.count("pin") == 1


@pytest.mark.parametrize("origin", ["http://mock.leapmotor.cn", "https://mock.leapmotor.cn:444",
                                    "https://evil.invalid#mock.leapmotor.cn", "https://u@mock.leapmotor.cn",
                                    "https://mock.leapmotor.cn/extra", "https://mock.leapmotor.cn.evil.invalid"])
def test_untrusted_origin_never_gets_a_credential(vehicle, origin):
    request = accepted(vehicle)
    vehicle.route["data"]["appRegion"] = origin
    assert vehicle.call("control/status", request) == "confirmed"
    assert vehicle.route_reads == 1 and vehicle.regional_reads == 0
    assert vehicle.client.calls.count(("query", "cloud-only-event")) == 1


@pytest.mark.parametrize("http,reply,error", [
    (401, {}, "upstream_auth"), (403, {}, "forbidden"), (429, {}, "rate_limited"),
    (200, {"code": 1023}, "rate_limited"),
    (200, {"code": 0, "data": {"vin": "other", "state": 1}}, "vehicle_unavailable"),
])
def test_no_fallback_on_revocation_cooldown_or_wrong_vin(vehicle, http, reply, error):
    request = accepted(vehicle)
    vehicle.http_status, vehicle.reply = http, reply
    with denied(error):
        vehicle.call("control/status", request)
    assert ("query", "cloud-only-event") not in vehicle.client.calls
    assert vehicle.client.calls.count("pin") == 1


def test_route_identity_must_match_and_owner_only_remains_supported(vehicle):
    vehicle.route["data"]["vin"] = "OTHER"
    request = accepted(vehicle)
    with denied("vehicle_unavailable"):
        vehicle.call("control/status", request)
    assert vehicle.regional_reads == 0 and ("query", "cloud-only-event") not in vehicle.client.calls
    vehicle.client.cloud["submit"] = {"code": 0, "data": {"msgId": "owner-only"}}
    receipt = vehicle.submit({"kind": "find"})
    assert vehicle.call("control/status", {"request_id": receipt["msgId"]}) == "confirmed"
    assert vehicle.client.calls.count(("query", "owner-only")) == 1


@pytest.mark.parametrize("status", ["confirmed", "failed", "pending"])
def test_simultaneous_readers_share_one_poll_but_check_each_grant(vehicle, monkeypatch, status):
    request_id = accepted(vehicle)["request_id"]
    controls = vehicle.service._controls
    from test_app_service import TOKEN
    binding = vehicle.authorizations[TOKEN][0]
    grant = replace(binding, device_id=commands.fingerprint([binding.device_id, TOKEN]))

    async def race():
        count = polls = 0
        arrived, started, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        original = controls._query_receipt

        async def poll(*args):
            nonlocal polls
            polls += 1
            started.set()
            await release.wait()
            return await original(*args)

        async def check():
            nonlocal count
            count += 1
            if count == 8:
                arrived.set()
            await arrived.wait()

        monkeypatch.setattr(controls, "_query_receipt", poll)
        monkeypatch.setattr(commands, "_read_status", lambda *_: status)
        readers = [asyncio.create_task(controls._status(grant, request_id, check)) for _ in range(8)]
        await asyncio.wait_for(started.wait(), 5)
        assert count == 8
        with denied("forbidden"):
            await controls._status(replace(grant, device_id="another"), request_id, check)
        readers[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await readers[0]
        release.set()
        assert await asyncio.gather(*readers[1:]) == [status] * 7
        assert polls == 1 and not controls._reading_receipts
        assert await controls._status(grant, request_id, check) == status
        assert polls == (2 if status == "pending" else 1)

    asyncio.run(race())
    assert vehicle.client.calls.count("pin") == 1


def test_receipt_commit_converges_across_services_and_never_overwrites_another_identity(vehicle, caplog):
    from test_app_service import TOKEN
    request_id = accepted(vehicle)["request_id"]
    binding = vehicle.authorizations[TOKEN][0]
    grant = replace(binding, device_id=commands.fingerprint([binding.device_id, TOKEN]))
    receipt = "cloud-only-event"
    journal = commands.Journal(vehicle.path)
    other = commands.Journal(vehicle.path)
    with denied("unavailable"):
        journal.finish_receipt(grant, request_id, "different", "confirmed")
    with denied("forbidden"):
        journal.finish_receipt(replace(grant, vehicle_ref="other"), request_id, receipt, "failed")
    assert journal.finish_receipt(grant, request_id, receipt, "failed") == "failed"
    assert other.finish_receipt(grant, request_id, receipt, "failed") == "failed"
    assert other.finish_receipt(grant, request_id, receipt, "confirmed") == "failed"
    assert "Conflicting receipt" in caplog.text and request_id not in caplog.text and receipt not in caplog.text
    assert vehicle.call("control/status", {"request_id": request_id}) == "failed"
    assert vehicle.client.calls.count("pin") == 1
