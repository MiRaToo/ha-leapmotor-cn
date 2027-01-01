"""Cloud adapter tests use only in-process doubles. No live connection or vehicle material."""
import asyncio
import base64
from hashlib import sha256
import json
import ssl
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest

from test_app_service import api, AppError, TOKEN, VIN as SERVICE_VIN
from test_app_phone_keys import Handset, Lab, recovery_approval, recovery_status
from _leapmore_service import app_phone_cloud as cloud

VIN = "TEST0000000000001"
CAR = {"vin": VIN, "carType": "C10"}
ORIGIN = "https://synthetic.leapmotor.com"
MOCK = {"vin":VIN, "keyType":"1", "ecdhPublicKey":"fixture", "passwordCard":"fixture",
        "plainText":"fixture", "signResult":"fixture"}


@pytest.fixture
def lab(monkeypatch):
    session = api.Session(account_id="mock", user_id="vehicle-profile", token="fake-account",
                          device_id="test-host", car_token="fake-service", hkdf_key_hex="00"*32,
                          operate_pwd="not-for-key-requests", car_vin=VIN, car_type="C10")
    client = api.LeapmotorClient(session)
    host = SimpleNamespace(client=client, vin=VIN, session_problem="")
    state = SimpleNamespace(host=host, key=Handset().key, provider=cloud.CloudPhoneProvider(), calls=[],
        status=200, response={"code":0,"data":{"bluetoothKey":MOCK}}, origin=ORIGIN, hosts=[],
        connect_error=None, post_error=None, submitted=0,
        config={"code":0,"data":{"vin": VIN, "config":{"4":{"mac":"0a0102aBcd20"}}}})

    def config(clone,path,params):
        assert clone is not client and clone.session is not session and not clone.session.operate_pwd
        assert path == api.EP_VEHICLE_CONFIG
        assert params == {"appVersion": session.version,"osType": "Android","vin": state.host.vin}
        state.calls.append("config")
        return state.config

    def route(clone,vin):
        assert clone.session.device_id == session.device_id and vin == state.host.vin
        state.calls.append("route")
        return state.origin

    class Transport:
        def __init__(self,hostname,*,timeout,context):
            assert hostname in ("synthetic.leapmotor.com", "appgateway.leapmotor.com") and timeout > 0
            assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
            state.calls.append("open")
            state.hosts.append(hostname)

        def connect(self):
            if state.connect_error:
                raise state.connect_error

        def request(self,method,path,body,headers):
            assert method == "POST" and path.endswith("/bluetoothkey/combine/syncBluetoothKeys")
            assert headers["APPImei"] == "test-host"
            assert headers["XFX-CDN-CROSS-NODE"] == "fake-account"
            assert b"not-for-key-requests" not in body and b"fake-account" not in body
            fields = parse_qs(body.decode())
            assert set(fields) == {"vin","timespan","nonce","deviceID","signStr"}
            assert fields["deviceID"] == [sha256(base64.b64decode(state.key)).hexdigest()[:32]]
            assert fields["vin"] == [state.host.vin]
            state.headers = headers
            state.calls.append("post")
            if state.post_error:
                raise state.post_error

        def getresponse(self):
            return self

        @property
        def status(self):
            return state.status

        def read(self,limit):
            assert limit == 65537
            return json.dumps(state.response).encode()[:limit]

        def close(self):
            state.calls.append("closed")

    monkeypatch.setattr(api.LeapmotorClient,"car_call",config)
    monkeypatch.setattr(api.LeapmotorClient,"_legacy_vehicle_base",route)
    monkeypatch.setattr(api,"_IPv4FirstHTTPSConnection",Transport)
    async def mark(route):
        state.submitted += 1
        return str(state.submitted)
    state.mark = mark
    return state


def run(lab, recovery=None):
    async def send():
        provider,host = lab.provider,lab.host
        prepared = await provider.prepare(host,CAR,lab.key)
        return await provider.enroll(host,CAR,prepared, before_send=lab.mark, recovery=recovery)
    return asyncio.run(send())


@pytest.mark.parametrize("family", ["C10", "C11", "C16", "B10", "T03", "A10", "", "future"])
def test_client_uses_requested_vehicle_profile_and_does_not_mutate_recorder(lab, family):
    client = cloud._client(lab.host, dict(CAR, carType=family))
    assert client.session.car_type == family and client.session.car_vin == VIN
    assert client.session.operate_pwd == ""
    assert lab.host.client.session.car_type == "C10" and lab.host.client.session.operate_pwd
    with pytest.raises(AppError, match="vehicle_unavailable"):
        cloud._client(lab.host, dict(CAR, vin="TEST0000000000002"))


def test_gateway_authenticates_first_and_only_post_to_assigned_origin(lab):
    lab.origin = api.BASE_URL
    run(lab)
    assert lab.calls == ["config", "route", "open", "post", "closed"]
    assert lab.headers["sign"] and lab.headers["token"] == "fake-service"
    assert lab.headers["userId"] == "vehicle-profile" and lab.headers["deviceId"] == "test-host"
    assert lab.headers["nonce"].isdigit() and lab.headers["digest"] == ""


def paired(lab, tmp_path):
    phone = Lab(tmp_path)
    phone.host.client.session = lab.host.client.session
    phone.host.client.session.car_vin = SERVICE_VIN
    lab.host = phone.host
    lab.key = phone.phone.key
    lab.config["data"]["vin"] = SERVICE_VIN
    lab.response["data"]["bluetoothKey"] = {**MOCK, "vin": SERVICE_VIN}
    phone.provider = lab.provider
    phone.service = phone.create()
    return phone


@pytest.mark.parametrize("problem", [TimeoutError(), OSError(), ssl.SSLError()])
def test_connect_failure_leaves_no_submission_even_after_restart(lab, tmp_path, problem):
    async def check():
        phone = paired(lab, tmp_path)
        lab.connect_error = problem
        request = phone.phone.request(await phone.approve())
        with pytest.raises(AppError, match="^bluetooth_not_sent$"):
            await phone.call("complete", request)
        phone.service = phone.create()
        assert (await recovery_status(phone))["enrollment"] == "available"
        assert lab.calls == ["config", "route", "open", "closed"]
    asyncio.run(check())


def test_approved_recovery_changes_route_only_for_matching_signature_failure(lab, tmp_path):
    async def check():
        phone = paired(lab, tmp_path)
        success = lab.response
        lab.response = {"code": 0, "result": 39}
        with pytest.raises(AppError, match="^delivery_unknown$"):
            await phone.call("complete", phone.phone.request(await phone.approve()))
        offer = await recovery_status(phone)
        assert offer["recovery"] == "submitted"
        assert await recovery_status(phone) == offer
        with pytest.raises(AppError, match="^conflict$"):
            await phone.approve()
        assert lab.calls.count("post") == 1 and "token" not in lab.headers
        lab.response = success
        recovery = await recovery_approval(phone, offer)
        reply = await phone.call("complete", phone.phone.request(recovery))
        assert phone.phone.read(reply)["activation"]["installation"] == sha256(base64.b64decode(lab.key)).hexdigest()[:32]
        assert lab.hosts == ["synthetic.leapmotor.com", "appgateway.leapmotor.com"]
        assert lab.headers["token"] == "fake-service" and lab.headers["sign"]
        assert lab.calls.count("post") == 2 and not lab.provider._gateway_hints
        assert (await recovery_status(phone))["recovery"] == "sealed"
        rows = phone.service._recent.read(phone.binding, TOKEN)
        assert {(row["route"], row["result"]) for row in rows if row["kind"] == "delivery"} == {
            ("center", "bluetooth_signature"), ("gateway", "ok")}
    asyncio.run(check())


@pytest.mark.parametrize("problem", ["timeout", "conflict", "payload", "different", "expired", "restart"])
def test_uncertain_delivery_or_unrelated_revision_never_switches_route(lab, problem):
    success = lab.response
    lab.response = {"result": 39}
    if problem == "timeout":
        lab.post_error = TimeoutError()
    elif problem == "conflict":
        lab.response["code"] = 40
    elif problem == "payload":
        lab.response["data"] = success["data"]
    with pytest.raises(AppError, match="^delivery_unknown$"):
        run(lab)
    assert lab.calls.count("post") == 1 and lab.submitted == 1
    if problem == "expired":
        lab.provider._gateway_hints["1"] = 0
    if problem == "restart":
        lab.provider = cloud.CloudPhoneProvider()
    lab.post_error, lab.response = None, success
    run(lab, "other" if problem == "different" else "1")
    assert lab.hosts == ["synthetic.leapmotor.com"] * 2 and "token" not in lab.headers


def test_disconnect_after_send_retains_registration_and_failed_recovery_keeps_it(lab, tmp_path):
    async def check():
        phone = paired(lab, tmp_path)
        lab.post_error = TimeoutError()
        with pytest.raises(AppError, match="^delivery_unknown$"):
            await phone.call("complete", phone.phone.request(await phone.approve()))
        phone.service = phone.create()
        offer = await recovery_status(phone)
        assert offer["recovery"] == "submitted"
        lab.connect_error = OSError()
        recovery = await recovery_approval(phone, offer)
        with pytest.raises(AppError, match="^bluetooth_not_sent$"):
            await phone.call("complete", phone.phone.request(recovery))
        assert await recovery_status(phone) == offer
        assert lab.calls.count("post") == 1
    asyncio.run(check())


def test_cancel_during_handshake_cannot_later_send(lab, tmp_path, monkeypatch):
    import threading

    async def check():
        phone = paired(lab, tmp_path)
        started, release, closed = threading.Event(), threading.Event(), threading.Event()
        connect = cloud._connect

        def delayed(host):
            conn = connect(host)
            conn.close = closed.set
            started.set()
            assert release.wait(5)
            return conn

        monkeypatch.setattr(cloud, "_connect", delayed)
        req = phone.phone.request(await phone.approve())
        task = asyncio.create_task(phone.call("complete", req))
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        try:
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release.set()
        assert await asyncio.to_thread(closed.wait, 5)
        assert (await recovery_status(phone))["enrollment"] == "available"
        assert "post" not in lab.calls
    asyncio.run(check())


def test_cancel_during_journal_write_rolls_back_before_post(lab, tmp_path, monkeypatch):
    async def check():
        phone = paired(lab, tmp_path)
        service = phone.service._phones
        record = service._record
        writing, release = asyncio.Event(), asyncio.Event()

        async def delayed(subject, *args):
            result = await record(subject, *args)
            if args and args[0] == "submitted":
                writing.set()
                await release.wait()
            return result

        monkeypatch.setattr(service, "_record", delayed)
        request = phone.phone.request(await phone.approve())
        task = asyncio.create_task(phone.call("complete", request))
        await asyncio.wait_for(writing.wait(), 5)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        phone.service = phone.create()
        assert (await recovery_status(phone))["enrollment"] == "available"
        assert "post" not in lab.calls and lab.calls[-1] == "closed"
    asyncio.run(check())


@pytest.mark.parametrize("field", ["result", "code", "status"])
@pytest.mark.parametrize("envelope", [{}, {"code": 0, "status": 200}])
@pytest.mark.parametrize("value", [39, "302002002", 302010205])
def test_signature_failure_is_classified_without_claiming_non_delivery(lab, field, value, envelope):
    lab.response = {**envelope, field: value, "message": "never expose"}
    with pytest.raises(AppError, match="^delivery_unknown$") as exc:
        run(lab)
    assert exc.value.public_error() == {"code": "delivery_unknown", "reason": "bluetooth_signature"}
    assert exc.value.signature_field == field
    assert lab.calls.count("post") == 1
    assert "token" not in lab.headers and "sign" not in lab.headers


@pytest.mark.parametrize("code,result,expected", [
    (0, "302002004", "upstream_auth"), (0, "403", "forbidden"), (0, 429, "rate_limited"),
    (40, 39, "delivery_unknown"), (39, "429", "delivery_unknown"),
    (0, True, "delivery_unknown"), (0, ["39"], "delivery_unknown"), (0, None, "delivery_unknown"),
])
def test_result_codes_and_ambiguous_envelopes(lab, code, result, expected):
    lab.response = {"code": code, "result": result}
    with pytest.raises(AppError) as exc:
        run(lab)
    assert exc.value.public_error() == {"code": expected}
    assert lab.calls.count("post") == 1


def test_current_host_login_and_paired_recipient_are_distinct(lab):
    assert lab.provider.ready(lab.host)
    target = sha256(base64.b64decode(lab.key)).hexdigest()[:32]
    lab.response = {"code":0, "message":"not-for-app", "data":{"token":"not-for-app",
        "bluetoothKey":{**MOCK,"accountId":"mock","deviceId":target,"unrelated":"omitted"}}}
    result = run(lab)
    assert lab.calls == ["config","route","open","post","closed"]
    assert set(result) == {"ecdhPublicKey","passwordCard","plainText","signResult","keyType","address","account","installation"}
    assert result["keyType"] == 1 and result["installation"] == target and result["account"] == "mock"
    assert result["address"] == "0A:01:02:AB:CD:20" and "not-for-app" not in str(result)
    assert lab.host.client.session.device_id == "test-host"
    assert lab.host.client.session.operate_pwd == "not-for-key-requests"


@pytest.mark.parametrize("bad", [
    {"deviceId":"not-this-recipient"},{"deviceID":"test-host"},{"vin":"TEST0000000000002"},
    {"accountId":"different"},{"targetDevice":"any"},{"boundDeviceId":"anything"},{"deviceBound":True},
    {"revoked":True},{"expired":True},{"signResult":""},{"keyType":False},{"keyType":3},{"passwordCard":"a"*4097},
])
def test_wrong_target_or_response_never_returned(lab,bad):
    lab.response = {"code":0,"data":{"bluetoothKey":{**MOCK,**bad}}}
    with pytest.raises(AppError,match="^delivery_unknown$"):
        run(lab)
    assert lab.calls.count("post") == 1 and lab.calls[-1] == "closed"


@pytest.mark.parametrize("status,body,code", [
    (401,{},"upstream_auth"),(403,{},"forbidden"),(429,{},"rate_limited"),(302,{},"delivery_unknown"),
    (500,{},"delivery_unknown"),(200,{"code":40},"forbidden"),(200,{"code":1023},"rate_limited"),
    (200,{"code":None,"data":MOCK},"delivery_unknown"),(200,{"result":0,"success":False},"delivery_unknown"),
    (200,{"code":0,"message":"x"*65537},"delivery_unknown"),
])
def test_no_implicit_retry_or_redirect_after_post(lab,status,body,code):
    lab.status,lab.response = status,body
    with pytest.raises(AppError,match="^"+code+"$"):
        run(lab)
    assert lab.calls.count("post") == 1 and lab.calls[-1] == "closed"


@pytest.mark.parametrize("origin", ["https://unrelated.invalid","https://mock@synthetic.leapmotor.com",
    "http://synthetic.leapmotor.com","https://synthetic.leapmotor.com/example","https://synthetic.leapmotor.com:444"])
def test_untrusted_route_stops_before_submission(lab,origin):
    lab.origin = origin
    with pytest.raises(AppError,match="^unavailable$"):
        run(lab)
    assert lab.calls == ["config","route"]


def test_failures_before_submission_do_not_request_a_key(lab):
    lab.config = {"code":0,"data":{"config":{"4":{"mac":"FFFFFFFFFFFF"}}}}
    with pytest.raises(AppError,match="^bluetooth_address$"):
        run(lab)
    lab.config["data"]["vin"] = "TEST0000000000002"
    with pytest.raises(AppError,match="^vehicle_unavailable$"):
        run(lab)
    lab.host.session_problem = "no session"
    assert not lab.provider.ready(lab.host)
    with pytest.raises(AppError,match="^upstream_auth$"):
        run(lab)
    assert lab.calls == ["config","config"]


def test_missing_mac_only_when_corebluetooth_requested_and_vin_matches(lab):
    lab.config = {"code": 0, "data": {"vin": VIN, "config": {"4": {}}}}
    with pytest.raises(AppError, match="^bluetooth_address$"):
        run(lab)
    assert lab.calls == ["config"]
    async def enroll():
        prepared = await lab.provider.prepare(lab.host, CAR, lab.key, discovery=True)
        assert prepared.address is None
        return await lab.provider.enroll(lab.host, CAR, prepared, before_send=lab.mark, recovery=None)
    reply = asyncio.run(enroll())
    assert "address" not in reply and reply["discovery"] == "corebluetooth-v1"
    assert lab.calls.count("post") == 1


@pytest.mark.parametrize("config", [
    {"vin": VIN, "config": {"4": {"mac": "FFFFFFFFFFFF"}}},
    {"vin": VIN, "config": {"4": {"mac": "000000000000"}}},
    {"vin": VIN, "config": {"4": {"mac": "invalid"}}},
    {"vin": VIN, "config": {"4": False}}, {"vin": VIN}, {"config": {}},
    {"vin": "TEST0000000000002", "config": {}},
])
def test_discovery_does_not_allow_invalid_configuration(lab, config):
    lab.config = {"code": 0, "data": config}
    with pytest.raises(AppError):
        asyncio.run(lab.provider.prepare(lab.host, CAR, lab.key, discovery=True))
    assert lab.calls == ["config"]


@pytest.mark.parametrize("version,minor", [
    ("1.8", 8), ("1.8.2", 8), ("1.9", 9), ("1.9.0", 9), ("2.0.0", 9), ("2.10", 9),
])
def test_existing_config_supplies_optional_bluetooth_profile(lab, version, minor):
    lab.config["data"]["config"]["4"].update(version=version, anchorPointParams="69;1.00;04;21")
    activation = run(lab)
    assert activation["protocolMinor"] == minor
    assert activation["calibration"] == "69;1.00;04;21"
    assert lab.calls == ["config", "route", "open", "post", "closed"]


def test_certificate_metadata_without_mac_in_corebluetooth_mode(lab):
    lab.config["data"]["config"] = {}
    lab.response["data"].update(bluetoothInfo="non-public,2.0.0", anchorPointParams="56;2.00;08;16")

    async def enroll():
        prepared = await lab.provider.prepare(lab.host, CAR, lab.key, discovery=True)
        return await lab.provider.enroll(lab.host, CAR, prepared, before_send=lab.mark, recovery=None)

    activation = asyncio.run(enroll())
    assert activation["protocolMinor"] == 9 and activation["calibration"] == "56;2.00;08;16"
    assert "address" not in activation and activation["discovery"] == "corebluetooth-v1"
    assert "non-public" not in str(activation)
    assert lab.calls == ["config", "route", "open", "post", "closed"]


def test_conflicting_hints_are_omitted_without_reissuing(lab):
    lab.config["data"]["config"]["4"].update(version="1.8", anchorPointParams="69;1.00;04;21")
    lab.response["data"]["bluetoothKey"] = dict(MOCK, protocolVersion="2.0.0", anchorPointParams="56;2.00;08;16")
    activation = run(lab)
    assert "protocolMinor" not in activation and "calibration" not in activation
    assert activation["signResult"] == MOCK["signResult"]
    assert lab.calls.count("post") == 1


def test_missing_config_vin_keeps_legacy_address_and_valid_certificate_hints(lab):
    lab.config["data"].pop("vin")
    lab.response["data"]["bluetoothKey"] = dict(MOCK, protocolVersion="1.9", anchorPointParams="255;655.35;251;255")
    activation = run(lab)
    assert activation["address"] == "0A:01:02:AB:CD:20"
    assert activation["protocolMinor"] == 9 and activation["calibration"] == "255;655.35;251;255"


@pytest.mark.parametrize("version,bad", [
    (None, False), (1.9, {}), ("", []), ("1.7", "0;2.00;08;16"), ("3.0", "256;2.00;08;16"),
    ("1.8-dev", "56;0.00;08;16"), ("1.9.0.1", "56;655.36;08;16"), ("2", "56;2.00;0;16"),
    ("2.x", "56;2.00;08;11"), ("1.90", "56;2.00;08;256"), ("1.9\n", "56;2.00;08;16\n"),
    ("v2.0", "56;2.0;08;16"), ("2.1-beta", "56;2.00;08;16;extra"), ("１.９", "５６;2.00;08;16"),
])
def test_bad_optional_metadata_does_not_break_legacy_enrollment(lab, version, bad):
    lab.config["data"].update(version="2.0.0")  # unrelated firmware version
    lab.config["data"]["config"]["4"].update(version=version, anchorPointParams=bad)
    lab.response["data"]["bluetoothKey"] = dict(MOCK, version="1.8", protocolMinor=9, calibration="56;2.00;08;16")
    activation = run(lab)
    assert "protocolMinor" not in activation and "calibration" not in activation
    assert activation["keyType"] == 1 and lab.calls.count("post") == 1


@pytest.mark.parametrize("scope", ["reply", "config", "bluetooth"])
def test_wrong_vehicle_in_config_stops_before_request(lab, scope):
    config = lab.config["data"]["config"]
    row = {"reply": lab.config, "config": config, "bluetooth": config["4"]}[scope]
    row.update(vin="TEST0000000000002", anchorPointParams="56;2.00;08;16")
    with pytest.raises(AppError, match="^vehicle_unavailable$"):
        run(lab)
    assert lab.calls == ["config"]
