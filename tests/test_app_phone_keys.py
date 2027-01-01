"""Synthetic phone installation. The temporary RSA key opens only test envelopes."""
import asyncio
import base64
from dataclasses import replace
import hashlib
import json
from uuid import uuid4

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import pytest

from test_app_service import AppError, AppService, Binding, Host, REF, TOKEN, VIN, ha
from test_app_lan import enroll, fixture, rpc, restart
from _leapmore_service import app_phone_cloud as cloud

SCOPES = frozenset(("state", "bluetooth", "control", "bluetooth_key"))
RECEIPT = {"purpose", "grant_id", "request_id", "receipt_id", "expires_at", "valid_until"}


def public(key):
    raw = key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return base64.b64encode(raw).decode()


def digest(*values):
    return hashlib.sha256("\n".join(values).encode()).hexdigest()


def fromurl(value):
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


class Handset:
    def __init__(self):
        self.device = ec.generate_private_key(ec.SECP256R1())
        self.key = public(self.device)
        self.recipient = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def request(self, receipt, *, account="mock"):
        previous = "-"
        if receipt["purpose"] == "continue":
            tag = digest("LeapMore/C10/account", self.key, VIN, account)
            previous = digest("LeapMore/C10/previous", receipt["receipt_id"], tag, VIN, "shared", "0")
        body = {k:receipt[k] for k in ("purpose","request_id","grant_id","receipt_id")}
        body.update(previous=previous, recipient=public(self.recipient))
        data = "\n".join(["LeapMore/C10/1", *body.values()]).encode("ascii")
        body["signature"] = base64.b64encode(self.device.sign(data,ec.ECDSA(hashes.SHA256()))).decode()
        return {"vehicle_ref":REF,**body}

    def read(self, reply):
        assert set(reply)=={"sealed"}
        header,wrapped,iv,body,tag = reply["sealed"].split(".")
        assert json.loads(fromurl(header))=={"alg":"RSA-OAEP-256","enc":"A256GCM"}
        key = self.recipient.decrypt(fromurl(wrapped),padding.OAEP(padding.MGF1(hashes.SHA256()),hashes.SHA256(),None))
        return json.loads(AESGCM(key).decrypt(fromurl(iv),fromurl(body)+fromurl(tag),header.encode()))


class Provider:
    def __init__(self):
        self.calls = []
        self.problem = None
        self.on_send = lambda: None

    def ready(self, host):
        return True

    async def prepare(self, host, vehicle, phone_key):
        assert len(phone_key) == 124
        self.calls.append("prepare")
        if self.problem == "bluetooth_address":
            raise AppError(self.problem)
        return object()

    async def enroll(self, host, vehicle, prepared, *, before_send, recovery):
        await before_send()
        self.calls.append("synchronize")
        self.on_send()
        if self.problem:
            raise AppError(self.problem)
        return {"only_a_fixture":"synthetic-data-not-a-key"}


class Lab:
    def __init__(self, folder):
        self.phone = Handset()
        self.host = Host(folder)
        self.host.vehicle.car_type = "C10"
        self.host.client.session.device_id = "simulated-login"
        self.provider = Provider()
        self.binding = Binding(REF,"phone-A",SCOPES,self.host,phone_key=self.phone.key)

        async def resolve(token):
            assert token == TOKEN
            return [self.binding] if self.binding else []

        self.create = lambda: AppService("installation",folder/"commands.sqlite",resolve,phone_provider=self.provider)
        self.service = self.create()

    async def call(self, name, body=None):
        return await self.service.handle("bluetooth/"+name,body or {"vehicle_ref":REF},TOKEN)

    async def approve(self, purpose="enroll"):
        status = await self.call("status")
        assert status["delegation"]=="paired-android-v1"
        request = dict(vehicle_ref=REF,purpose=purpose,request_id=str(uuid4()),grant_id=status["grant_id"])
        approval = await self.call("authorize", request)
        assert set(approval)==RECEIPT
        return approval


@pytest.mark.parametrize("purpose", ["enroll","continue"])
@pytest.mark.parametrize("family", ["C10", "C11", "C16", "T03", "A10", "B10", "new", ""])
def test_native_only_reply_durable_grant_and_duplicate_block(tmp_path,purpose,family):
    async def run():
        lab = Lab(tmp_path)
        lab.host.vehicle.car_type = family
        receipt = await lab.approve(purpose)
        body = lab.phone.request(receipt)
        assert not lab.provider.calls
        reply = await lab.call("complete",body)
        assert "synthetic" not in str(reply)
        pending = lab.phone.read(reply)
        assert pending["vin"]==VIN and pending["purpose"]==purpose
        assert pending["account_tag"]==digest("LeapMore/C10/account",lab.phone.key,VIN,"mock")
        assert ("activation" in pending)==(purpose=="enroll")
        assert lab.provider.calls==(["prepare","synchronize"] if purpose=="enroll" else [])
        with pytest.raises(AppError):
            await lab.call("complete",body)
        lab.service = lab.create()
        assert (await lab.call("status"))["enrollment"]=="unsupported"
        lease = await lab.approve("continue")
        assert "activation" not in lab.phone.read(await lab.call("complete",lab.phone.request(lease)))
        lab.binding = replace(lab.binding,phone_key=Handset().key)
        assert (await lab.call("status"))["reason"]=="phone_already_bound"
        stored = (tmp_path/"commands.sqlite").read_bytes()
        for value in (VIN,TOKEN,"synthetic-data",lab.phone.key,"simulated-login"):
            assert value.encode() not in stored
    asyncio.run(run())


@pytest.mark.parametrize("mutation", ["different-phone","recipient","wrong-account","role","door","expired",
    "revoke","scope","request","receipt","extra","rotate","car","family","history","cancel"])
def test_mismatched_or_stale_native_proof_never_contacts_cloud(tmp_path,mutation):
    async def run():
        lab = Lab(tmp_path)
        receipt = await lab.approve("continue" if mutation=="wrong-account" else "enroll")
        req = lab.phone.request(receipt,account="different")
        if mutation=="different-phone": req = Handset().request(receipt)
        if mutation=="recipient": req["recipient"] = public(Handset().recipient)
        if mutation=="role": lab.host.vehicle.source = "owner"
        if mutation=="door": lab.host.vehicle.raw["rightList"] = "120"
        if mutation=="expired": lab.host.vehicle.raw.update(durationType=2,expireTime="1609459200000")
        if mutation=="revoke": lab.binding = None
        if mutation=="scope": lab.binding = replace(lab.binding,scopes=SCOPES-{"bluetooth_key"})
        if mutation=="history": lab.binding = replace(lab.binding,history_only=True)
        if mutation=="request": req["request_id"] = str(uuid4())
        if mutation=="receipt": req["receipt_id"] = str(uuid4())
        if mutation=="extra": req["account"] = "mock"
        if mutation=="rotate": lab.host.client.session.device_id = "new-device"
        if mutation=="car": req["vehicle_ref"] = "wrong"
        if mutation=="family": lab.host.vehicle.car_type = "C16"
        if mutation=="cancel": lab.service = lab.create()
        with pytest.raises(AppError):
            await lab.call("complete",req)
        assert not lab.provider.calls
    asyncio.run(run())


@pytest.mark.parametrize("problem", ["during-sync","delivery_unknown","bluetooth_address","forbidden","rate_limited"])
def test_cloud_response_or_permission_loss_never_retries_unknown(tmp_path,problem):
    async def run():
        lab = Lab(tmp_path)
        req = lab.phone.request(await lab.approve())
        if problem=="during-sync":
            lab.provider.on_send = lambda:setattr(lab,"binding",None)
        else:
            lab.provider.problem = problem
        with pytest.raises(AppError) as exc:
            await lab.call("complete",req)
        assert exc.value.code==("unauthorized" if problem=="during-sync" else problem)
        if problem!="during-sync":
            lab.service = lab.create()
            assert ((await lab.call("status"))["enrollment"]=="available")==(
                problem in ("bluetooth_address","forbidden","rate_limited"))
        assert lab.provider.calls.count("synchronize")==int(problem!="bluetooth_address")
    asyncio.run(run())


@pytest.mark.parametrize("family", ["C10", "C11", "B10"])
def test_ha_lan_real_invitation_full_grant_and_restart(fixture, family):
    async def run():
        fixture.host.vehicle.car_type = family
        fixture.entry.options[ha.SCOPES_KEY] = ["control","bluetooth","bluetooth_key"]
        phone = Handset()
        token = (await enroll(fixture, phone_key=phone.key))["token"]
        manager = restart(fixture.manager)
        provider = Provider()
        manager.service._phones.provider = provider
        assert (await rpc(manager,token))["bluetooth_enrollment"] == "paired-android-v1"
        status = await rpc(manager,token,"bluetooth/status",{"vehicle_ref":REF})
        req = dict(vehicle_ref=REF,purpose="enroll",request_id=str(uuid4()),grant_id=status["grant_id"])
        receipt = await rpc(manager,token,"bluetooth/authorize",req)
        reply = await rpc(manager,token,"bluetooth/complete",phone.request(receipt))
        assert phone.read(reply)["vin"]==VIN and provider.calls==["prepare","synchronize"]
    asyncio.run(run())


async def recovery_status(lab):
    return await lab.call("status", {"vehicle_ref": REF, "recovery": "manual-v1"})


async def recovery_approval(lab, offer, purpose="enroll"):
    return await lab.call("authorize", dict(vehicle_ref=REF, purpose=purpose, request_id=str(uuid4()),
                                            grant_id=offer["grant_id"], recovery_id=offer["recovery_id"]))


@pytest.mark.parametrize("stage", ["active", "submitted", "sealed", "continued"])
def test_upgrade_manual_recovery_only_once_per_registration(tmp_path, stage):
    import sqlite3

    async def run():
        lab = Lab(tmp_path)
        approval = await lab.approve()
        await lab.call("complete", lab.phone.request(approval))
        # Simulate a legacy journal. No key was saved by this installation.
        with sqlite3.connect(tmp_path / "commands.sqlite") as db:
            db.execute("UPDATE phone_enrollments SET stage=?", (stage,))
        lab.service = lab.create()
        old = await lab.call("status")
        assert "recovery" not in old and old["enrollment"] == "unsupported"
        offer = await recovery_status(lab)
        assert offer["recovery"] == stage and offer["continuation"] == "available"
        with pytest.raises(AppError):
            await lab.approve()
        with pytest.raises(AppError):
            await recovery_approval(lab, offer, "continue")
        assert lab.provider.calls.count("synchronize") == 1
        approved = await recovery_approval(lab, offer)
        with pytest.raises(AppError):
            await recovery_approval(lab, offer)
        request = lab.phone.request(approved)
        results = await asyncio.gather(lab.call("complete", request), lab.call("complete", request),
                                       return_exceptions=True)
        assert sum(isinstance(r, AppError) for r in results) == 1
        assert "activation" in lab.phone.read(next(r for r in results if isinstance(r, dict)))
        assert lab.provider.calls.count("synchronize") == 2
        with pytest.raises(AppError):
            await recovery_approval(lab, offer)
        before_continue = await recovery_status(lab)
        assert before_continue["recovery"] == "sealed"
        continued = await lab.approve("continue")
        assert "activation" not in lab.phone.read(await lab.call("complete", lab.phone.request(continued)))
        assert (await recovery_status(lab))["recovery"] == "continued"
        with pytest.raises(AppError):
            await recovery_approval(lab, before_continue)
        assert lab.provider.calls.count("synchronize") == 2

    asyncio.run(run())


def test_signature_indication_is_read_only_recoverable_after_restart(tmp_path):
    async def run():
        lab = Lab(tmp_path)

        async def rejected(*_, before_send, recovery):
            await before_send()
            lab.provider.calls.append("synchronize")
            cloud._success({"result": "39", "status": 200, "message": "sensitive"}, submitted=True)

        lab.provider.enroll = rejected
        request = lab.phone.request(await lab.approve())
        with pytest.raises(AppError, match="^delivery_unknown$") as error:
            await lab.call("complete", request)
        assert error.value.public_error()["reason"] == "bluetooth_signature"
        # Approval and delivery can share a millisecond. Match the operation.
        log, = [row for row in lab.service._recent.read(lab.binding, TOKEN) if row["kind"] == "delivery"]
        assert (log["stage"], log["field"], log["result"]) == ("issue", "result", "bluetooth_signature")
        assert "sensitive" not in str(log)
        lab.service = lab.create()
        first = await recovery_status(lab)
        assert first["recovery"] == "submitted" and await recovery_status(lab) == first
        with pytest.raises(AppError, match="^conflict$"):
            await lab.approve()
        assert lab.provider.calls.count("synchronize") == 1
    asyncio.run(run())


def test_unknown_delivery_then_denial_does_not_drop_prior_record(tmp_path):
    async def run():
        lab = Lab(tmp_path)
        lab.provider.problem = "delivery_unknown"
        with pytest.raises(AppError):
            await lab.call("complete", lab.phone.request(await lab.approve()))
        lab.service = lab.create()
        offer = await recovery_status(lab)
        assert offer["recovery"] == "submitted"
        lab.provider.problem = "forbidden"
        with pytest.raises(AppError):
            await lab.call("complete", lab.phone.request(await recovery_approval(lab, offer)))
        fresh = await recovery_status(lab)
        assert fresh["recovery"] == "submitted" and fresh["recovery_id"] != offer["recovery_id"]
        lab.provider.problem = None
        await lab.call("complete", lab.phone.request(await recovery_approval(lab, fresh)))
        assert (await recovery_status(lab))["recovery"] == "sealed"
    asyncio.run(run())


def test_replacement_only_after_previous_installation_is_revoked(tmp_path):
    async def run():
        lab = Lab(tmp_path)
        await lab.call("complete", lab.phone.request(await lab.approve()))
        old = lab.binding
        lab.phone = Handset()
        lab.binding = replace(old, phone_key=lab.phone.key, device_id="phone-B")
        assert (await recovery_status(lab))["reason"] == "phone_already_bound"
        registered = True

        async def exists(target):
            return registered

        lab.service._phones.phone_registered = exists
        assert (await recovery_status(lab))["reason"] == "phone_already_bound"
        registered = False
        offer = await recovery_status(lab)
        assert offer["recovery"] == "transfer" and offer["continuation"] == "unsupported"
        request = lab.phone.request(await recovery_approval(lab, offer))
        registered = True
        with pytest.raises(AppError):
            await lab.call("complete", request)
        assert lab.provider.calls.count("synchronize") == 1
        registered = False
        await lab.call("complete", request)
        assert lab.provider.calls.count("synchronize") == 2
        assert (await recovery_status(lab))["recovery"] == "sealed"
        lab.binding = old
        assert (await lab.call("status"))["reason"] == "phone_already_bound"
    asyncio.run(run())


@pytest.mark.parametrize("days", [0, 4])
def test_vehicle_validity_does_not_extend_share_or_replay_legacy_grants(tmp_path, days):
    async def run():
        from time import time
        lab = Lab(tmp_path)
        now = int(time()*1000)
        expiry = now + days*86_400_000 if days else 0
        lab.host.vehicle.raw["expireTime"] = expiry
        expected = expiry or 253_402_300_799_000
        legacy = await lab.call("status")
        assert now < legacy["valid_until"] <= now + 86_400_000
        params = dict(vehicle_ref=REF, validity="vehicle-v1")
        status = await lab.call("status", params)
        assert status["valid_until"] == expected
        assert legacy["grant_id"] == status["grant_id"]
        with pytest.raises(AppError):
            await lab.call("status", dict(params, validity="unknown"))
        approval = await lab.call("authorize", dict(params, purpose="enroll", request_id=str(uuid4()),
                                                    grant_id=status["grant_id"]))
        assert approval["valid_until"] == expected
        assert approval["expires_at"] <= now + 60_000
        sealed = lab.phone.read(await lab.call("complete", lab.phone.request(approval)))
        assert sealed["valid_until"] == expected and sealed["share_until"] == expiry
        assert lab.provider.calls.count("synchronize") == 1
        if days:
            lab.host.vehicle.raw["expireTime"] = now - 1000
            with pytest.raises(AppError):
                await lab.call("status", params)
    asyncio.run(run())


def test_optional_vehicle_hints_only_in_sealed_activation(tmp_path):
    async def run():
        lab = Lab(tmp_path)
        profile = {"protocolMinor": 9, "calibration": "69;1.00;04;21"}

        async def enroll(*args, before_send, recovery):
            await before_send()
            return dict(profile, only_a_fixture="synthetic-data-not-a-key")

        lab.provider.enroll = enroll
        receipt = await lab.approve()
        reply = await lab.call("complete", lab.phone.request(receipt))
        pending = lab.phone.read(reply)
        assert profile.items() <= pending["activation"].items()
        assert not profile.keys() & pending.keys()
        lease = await lab.approve("continue")
        continued = lab.phone.read(await lab.call("complete", lab.phone.request(lease)))
        assert "activation" not in continued and not profile.keys() & continued.keys()
        stored = (tmp_path / "commands.sqlite").read_bytes()
        for field in (*profile.keys(), profile["calibration"]):
            assert field.encode() not in stored

    asyncio.run(run())
