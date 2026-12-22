"""Pipe-only test fixture shared by the Python service and mobile browser tests.

Reads synthetic requests from a parent test runner. No HTTP client or vehicle
transport. This file is outside all shipping component and server bundles.
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
import sys
import tempfile

import pytest

from test_app_bluetooth import (vehicle_host, AppError, AppService, Binding, KeySubject, SCOPES,
                                TestIssuerFixture, fingerprint)
from test_app_lan import enroll, fixture, ha, Post
from test_app_service import frame


def offline(event, args):
    if event in {"socket.connect", "socket.bind", "socket.getaddrinfo"}:
        raise AssertionError("Network access is forbidden in the phone lab")


async def exercise(folder, patch, existing, lan, wrong_vehicle):
    ref, token, vin = "second", "synthetic-device-test-only", "TEST0000000000000"
    if lan:
        channel = fixture.__wrapped__(folder, patch)
        manager, host = channel.manager, channel.host
        host.vin = host.vehicle.vin = channel.entry.data["vin"] = vin
        host.vehicle.car_type = "B10"
        if not wrong_vehicle:
            host.state = frame(vin)
        channel.entry.options[ha.REF] = ref
        channel.entry.options[ha.SCOPES_KEY] = ["control", "bluetooth"]
        host.client.session.device_id = "test-backend-login"
        paired = await enroll(channel)
        digest, = manager.data["devices"]
        pair = fingerprint([paired["instance_id"], ref, paired["device_id"], digest])
        issuer = TestIssuerFixture(KeySubject(pair, host.client.session.account_id,
                                              host.client.session.device_id, vin, True, 0))
        manager.service = AppService(paired["instance_id"], host.path, manager.resolve, key_issuer=issuer)
        print(json.dumps({"id": 0, "boot": paired}), flush=True)
    else:
        host, issuer = vehicle_host(folder)
        host.vin = host.vehicle.vin = vin
        host.service.instance_id = "fixture"
        host.authorizations = {token: [Binding(ref, "phone", SCOPES, host)]}
        pair = fingerprint(["fixture", ref, "phone", token])
        subject = replace(issuer.grant.subject, vin=host.vin, pairing=pair)
        issuer.grant = replace(issuer.grant, subject=subject)
        print(json.dumps({"id": 0, "boot": None}), flush=True)
    if existing:
        issuer.existing = issuer.previous_key()
    for line in sys.stdin:
        row = json.loads(line)
        op, params = row["op"], row["params"]
        try:
            if op == "test/lan":
                assert lan and set(json.loads(params)) == {"data", "id", "iv"}
                request = params.encode()
                packet = await manager.lan.handle(Post(request, raw=True))
                assert packet is not None
                result = json.dumps(packet)
            elif op in ("bluetooth/status", "bluetooth/authorize"):
                assert not lan and params.get("vehicle_ref") == ref
                result = await host.service.handle(op, params, token)
            elif op == "test/begin":
                assert params["purpose"] in ("enroll", "continue")
                result = issuer.local_request(params["purpose"])
            elif op == "test/redeem":
                before = issuer.existing
                limit = issuer.grant.expires_at
                if params["purpose"] == "continue":
                    assert before
                    limit = min(limit, before.valid_until)
                assert params["grant_id"] == issuer.grant.revision and params["valid_until"] == limit
                result = ({"grantId": issuer.grant.revision, "validUntil": limit}
                          if issuer.native_redeem(params) else None)
            elif op == "test/align":
                assert lan and wrong_vehicle
                host.state = frame(vin)
                result = True
            elif op == "test/change-grant":
                from uuid import uuid4
                issuer.grant = replace(issuer.grant, revision=str(uuid4()))
                result = True
            elif op == "test/change-owner":
                assert existing and issuer.existing is not None
                issuer.existing = replace(issuer.existing, account="different-subaccount")
                result = True
            elif op == "test/revoke":
                issuer.grant = None
                result = True
            elif op == "test/finish":
                assert set(host.client.calls) <= {"grants"}
                assert not host.path.exists()
                result = {"approvals": issuer.calls.count("approve"), "existing": issuer.existing is not None,
                          "other_owner": bool(issuer.existing and issuer.existing.account == "different-subaccount")}
            else:
                raise AssertionError("unexpected operation")
            output = {"result": result}
        except AppError as exc:
            output = {"error": {"code": exc.code}}
        print(json.dumps({"id": row["id"], **output}), flush=True)


if __name__ == "__main__":
    sys.addaudithook(offline)
    assert sys.argv[1] in ("enroll", "continue") and sys.argv[2:] in ([], ["--lan"], ["--lan", "--wrong-vehicle"])
    with tempfile.TemporaryDirectory(prefix="c10-sim-") as work, pytest.MonkeyPatch.context() as patch:
        asyncio.run(exercise(Path(work), patch, sys.argv[1] == "continue", "--lan" in sys.argv,
                             "--wrong-vehicle" in sys.argv))
