"""Cloud adapter tests use only in-process doubles. No live connection or vehicle material."""
import asyncio
import base64
from hashlib import sha256
import json
import ssl
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest

from test_app_service import api, AppError
from test_app_phone_keys import Handset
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
        status=200, response={"code":0,"data":{"bluetoothKey":MOCK}}, origin=ORIGIN,
        config={"code":0,"data":{"vin": VIN, "config":{"4":{"mac":"0a0102aBcd20"}}}})

    def config(clone,path,params):
        assert clone is not client and clone.session is not session and not clone.session.operate_pwd
        assert path == api.EP_VEHICLE_CONFIG
        assert params == {"appVersion": session.version,"osType": "Android","vin": VIN}
        state.calls.append("config")
        return state.config

    def route(clone,vin):
        assert clone.session.device_id == session.device_id and vin == VIN
        state.calls.append("route")
        return state.origin

    class Transport:
        def __init__(self,hostname,*,timeout,context):
            assert hostname == "synthetic.leapmotor.com" and timeout > 0
            assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
            state.calls.append("open")

        def request(self,method,path,body,headers):
            assert method == "POST" and path.endswith("/bluetoothkey/combine/syncBluetoothKeys")
            assert headers["APPImei"] == "test-host"
            assert headers["XFX-CDN-CROSS-NODE"] == "fake-account"
            assert b"not-for-key-requests" not in body and b"fake-account" not in body
            fields = parse_qs(body.decode())
            assert set(fields) == {"vin","timespan","nonce","deviceID","signStr"}
            assert fields["deviceID"] == [sha256(base64.b64decode(state.key)).hexdigest()[:32]]
            assert fields["vin"] == [VIN]
            state.calls.append("post")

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
    monkeypatch.setattr(cloud.http.client,"HTTPSConnection",Transport)
    return state


def run(lab):
    async def send():
        provider,host = lab.provider,lab.host
        prepared = await provider.prepare(host,CAR,lab.key)
        return await provider.enroll(host,CAR,prepared)
    return asyncio.run(send())


@pytest.mark.parametrize("family", ["C10", "C11", "C16", "B10", "T03", "A10", "", "future"])
def test_client_uses_requested_vehicle_profile_and_does_not_mutate_recorder(lab, family):
    client = cloud._client(lab.host, dict(CAR, carType=family))
    assert client.session.car_type == family and client.session.car_vin == VIN
    assert client.session.operate_pwd == ""
    assert lab.host.client.session.car_type == "C10" and lab.host.client.session.operate_pwd
    with pytest.raises(AppError, match="vehicle_unavailable"):
        cloud._client(lab.host, dict(CAR, vin="TEST0000000000002"))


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
        return await lab.provider.enroll(lab.host, CAR, prepared)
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
