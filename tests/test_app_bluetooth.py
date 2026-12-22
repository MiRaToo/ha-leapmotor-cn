"""Vehicle delegation contract using inert references only. No car or phone access."""
from __future__ import annotations

import asyncio
from dataclasses import replace
import json
from uuid import uuid4

import pytest

from test_app_service import AppError, AppService, Binding, Host, REF, SCOPES, TOKEN, VIN, denied
from _leapmore_service.app_bluetooth import DeviceConsent, ExistingKey, KeySubject, PendingApproval
from _leapmore_service.app_journal import fingerprint
from _leapmore_service.app_models import now_ms


class TestIssuerFixture:
    """A test double for *independent* OEM consent and native single-use redemption."""
    __test__ = False

    def __init__(self, subject):
        self.grant = DeviceConsent(subject, "synthetic-handset-a", str(uuid4()),
                                   frozenset({"enroll", "continue"}), now_ms() + 600_000)
        self.requests = {}
        self.receipts = {}
        self.existing = None
        self.before_return = None
        self.on_consent = None
        self.calls = []

    def previous_key(self):
        subject = self.grant.subject
        return ExistingKey(subject.account, self.grant.target, subject.vin, subject.shared, subject.share_until,
                           now_ms() + 120_000, True)

    def local_request(self, purpose, *, device="synthetic-handset-a"):
        value = str(uuid4())
        self.requests[value] = (device, purpose)
        return {"purpose": purpose, "request_id": value, "grant_id": self.grant.revision if self.grant else str(uuid4())}

    async def consent(self, subject):
        self.calls.append("consent")
        if self.on_consent:
            self.on_consent()
        return self.grant if self.grant and self.grant.subject == subject else None

    async def approve(self, consent, request_id, purpose):
        self.calls.append("approve")
        if self.requests.pop(request_id, None) != (consent.target, purpose) or consent != self.grant:
            raise AppError("forbidden")
        if purpose == "continue" and self.existing is None:
            raise AppError("forbidden")
        if purpose == "enroll" and self.existing is not None:
            raise AppError("conflict")
        receipt = PendingApproval(consent, request_id, purpose, str(uuid4()), now_ms() + 30_000, self.existing)
        if self.before_return:
            receipt = await self.before_return(receipt)
        self.receipts[receipt.receipt_id] = receipt
        return receipt

    def native_redeem(self, reply, device="synthetic-handset-a"):
        receipt = self.receipts.get(reply["receipt_id"])
        if not receipt or receipt.request_id != reply["request_id"] or receipt.purpose != reply["purpose"]:
            return False
        if receipt.consent != self.grant or device != receipt.consent.target or now_ms() >= receipt.expires_at:
            return False
        self.receipts.pop(reply["receipt_id"])
        if receipt.purpose == "enroll":
            self.existing = self.previous_key()
        else:
            assert self.existing == receipt.previous
        return True


def vehicle_host(tmp_path):
    host = Host(tmp_path)
    host.vehicle.car_type = "C10"
    host.client.session.account_id = "test-subaccount"
    host.client.session.device_id = "backend-login-device"
    issuer = TestIssuerFixture(KeySubject(fingerprint(["test", REF, "one", TOKEN]), "test-subaccount",
                                          "backend-login-device", VIN, True, 0))
    host.service = AppService("test", host.path, host.resolve, key_issuer=issuer)
    return host, issuer


def test_unchanged_default_service_has_no_issuer(tmp_path):
    host = Host(tmp_path)
    host.vehicle.car_type = "C10"
    with denied("unsupported"):
        host.call("bluetooth/authorize", {"purpose": "enroll", "request_id": str(uuid4())})
    assert host.client.calls == []
    assert host.call("bluetooth/status")["enrollment"] == "unsupported"


@pytest.mark.parametrize("family", ["C01", "C10", "C11", "C16", "T03", "A10", "B10", "S01", "new", ""])
def test_no_login_or_key_material_in_phone_data(tmp_path, family):
    host, issuer = vehicle_host(tmp_path)
    host.vehicle.car_type = family
    assert host.call("bluetooth/status") == {
        "door_access": "allowed", "delegation": "issuer-v1", "grant_id": issuer.grant.revision,
        "valid_until": issuer.grant.expires_at, "enrollment": "available", "continuation": "available",
    }
    for purpose in ("enroll", "continue"):
        request = issuer.local_request(purpose)
        reply = host.call("bluetooth/authorize", request)
        assert set(reply) == {"receipt_id", "expires_at", "request_id", "purpose", "grant_id", "valid_until"}
        assert reply["grant_id"] == request["grant_id"]
        assert reply["valid_until"] == (issuer.existing.valid_until if purpose == "continue" else issuer.grant.expires_at)
        assert reply["purpose"] == purpose and reply["request_id"] == request["request_id"]
        assert not any(value in json.dumps(reply) for value in (
            VIN, TOKEN, issuer.grant.target, issuer.grant.subject.account, issuer.grant.subject.pairing,
            issuer.grant.subject.backend_login_device, "password", "signResult"))
        assert not issuer.native_redeem(reply, "synthetic-handset-b")
        assert issuer.native_redeem(reply) and not issuer.native_redeem(reply)
        with denied("forbidden"):
            host.call("bluetooth/authorize", request)
    assert set(host.client.calls) == {"grants"}
    assert not host.path.exists()


def test_no_automatic_reissue_or_claim_on_another_phone(tmp_path):
    host, issuer = vehicle_host(tmp_path)
    for request in (issuer.local_request("continue"), issuer.local_request("enroll", device="other"),
                    {**issuer.local_request("continue"), "purpose": "enroll"}):
        with denied("forbidden"):
            host.call("bluetooth/authorize", request)
    initial = host.call("bluetooth/authorize", issuer.local_request("enroll"))
    assert issuer.native_redeem(initial)
    with denied("conflict"):
        host.call("bluetooth/authorize", issuer.local_request("enroll"))
    issuer.grant = replace(issuer.grant, target="synthetic-handset-b")
    with denied("forbidden"):
        host.call("bluetooth/authorize", issuer.local_request("continue", device=issuer.grant.target))


@pytest.mark.parametrize("params", [
    {"grant_id": "invalid"}, {"grant_id": False}, {"purpose": "replace"}, {"purpose": []}, {"purpose": "continue "}, {"request_id": "private"},
    {"request_id": "00000000-0000-0000-0000-000000000000"}, {"device_id": "a"},
    {"account_id": "a"}, {"vin": VIN}, {"token": "a"}, {"target": "a"}, {"receipt_id": "a"},
    {"plainText": "a"}, {"automatic": True}, {"proof": "a"},
])
def test_phone_cannot_choose_issuer_target_or_upload_a_key(tmp_path, params):
    host, issuer = vehicle_host(tmp_path)
    with denied("invalid_format"):
        host.call("bluetooth/authorize", {**issuer.local_request("enroll"), **params})
    assert issuer.calls == []


@pytest.mark.parametrize("change", ["history", "no_control", "no_query", "no_door", "no_module",
                                     "expired_share", "wrong_role", "wrong_account", "relogin",
                                     "no_consent", "expired_consent", "one_purpose"])
def test_consent_is_independent_of_door_grant(tmp_path, change):
    host, issuer = vehicle_host(tmp_path)
    if change == "history":
        host.authorizations[TOKEN] = [Binding(REF, "one", SCOPES, host, history_only=True)]
    if change == "no_control":
        host.allow("state", "bluetooth")
    if change == "no_query":
        host.allow("state", "control")
    if change == "no_door":
        host.vehicle.raw.update(rightList="120")
    if change == "no_module":
        host.vehicle.raw.update(moduleRights="300")
    if change == "expired_share":
        host.vehicle.raw.update(expireTime=now_ms() - 60000)
    if change == "wrong_role":
        host.vehicle.source = "owner"
    if change == "wrong_account":
        host.client.session.account_id = "other"
    if change == "relogin":
        host.client.session.device_id = "new-login"
    if change == "no_consent":
        issuer.grant = None
    if change == "expired_consent":
        issuer.grant = replace(issuer.grant, expires_at=now_ms() - 1)
    if change == "one_purpose":
        issuer.grant = replace(issuer.grant, purposes=frozenset({"continue"}))
        assert host.call("bluetooth/status")["enrollment"] == "unsupported"
    with denied("forbidden"):
        host.call("bluetooth/authorize", issuer.local_request("enroll"))
    assert "approve" not in issuer.calls


@pytest.mark.parametrize("change", ["target", "receipt", "purpose", "request", "expiry", "too_long",
                                     "pairing", "scope", "login", "rights", "consent", "share_period"])
def test_late_approval_is_not_returned_after_change(tmp_path, change):
    host, issuer = vehicle_host(tmp_path)

    async def change_while_approving(r):
        if change == "target":
            return replace(r, consent=replace(r.consent, target="other"))
        if change == "receipt":
            return replace(r, receipt_id="private")
        if change == "purpose":
            return replace(r, purpose="continue")
        if change == "request":
            return replace(r, request_id=str(uuid4()))
        if change == "expiry":
            return replace(r, expires_at=now_ms() - 1)
        if change == "too_long":
            return replace(r, expires_at=now_ms() + 999_000)
        if change == "pairing":
            host.authorizations.clear()
        if change == "scope":
            host.allow("state", "bluetooth")
        if change == "login":
            host.client.session.account_id = "another-account"
        if change == "rights":
            host.vehicle.raw.update(rightList="120")
        if change == "consent":
            issuer.grant = replace(issuer.grant, revision=str(uuid4()))
        if change == "share_period":
            host.vehicle.raw.update(expireTime=now_ms() + 60_000)
        return r

    issuer.before_return = change_while_approving
    with denied("unauthorized" if change == "pairing" else "forbidden"):
        host.call("bluetooth/authorize", issuer.local_request("enroll"))
    assert issuer.calls.count("approve") == 1 and issuer.existing is None


def test_cancellation_and_concurrency(tmp_path):
    host, issuer = vehicle_host(tmp_path)

    async def exercise():
        entered = asyncio.Event()

        async def wait_for_cancel(_):
            entered.set()
            await asyncio.Event().wait()

        issuer.before_return = wait_for_cancel
        args = {"vehicle_ref": REF, **issuer.local_request("enroll")}
        first = asyncio.create_task(host.service.handle("bluetooth/authorize", args, TOKEN))
        await asyncio.wait_for(entered.wait(), 1)
        with denied("conflict"):
            await host.service.handle("bluetooth/authorize", args, TOKEN)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        issuer.before_return = None
        with denied("forbidden"):
            await host.service.handle("bluetooth/authorize", args, TOKEN)
        args.update(issuer.local_request("enroll"))
        reply = await host.service.handle("bluetooth/authorize", args, TOKEN)
        assert issuer.native_redeem(reply)

    asyncio.run(exercise())


def test_changed_pairing_and_provider_error_sanitized(tmp_path):
    host, issuer = vehicle_host(tmp_path)
    host.authorizations["new-pairing"] = host.authorizations[TOKEN]
    with denied("forbidden"):
        host.call("bluetooth/authorize", issuer.local_request("enroll"), token="new-pairing")
    assert "approve" not in issuer.calls

    def private_error():
        raise AppError("private-detail")

    issuer.on_consent = private_error
    with denied("unavailable"):
        host.call("bluetooth/status")


def test_prior_direct_key_on_the_same_physical_phone_requires_new_consent_after_repair(tmp_path):
    host, issuer = vehicle_host(tmp_path)
    original = issuer.existing = issuer.previous_key()
    host.client.session.device_id = "fresh-backend-login"
    host.authorizations["fresh-pair"] = [Binding(REF, "new-device-ref", SCOPES, host)]
    with denied("forbidden"):
        host.call("bluetooth/authorize", issuer.local_request("continue"), token="fresh-pair")
    # Fresh pairing and explicit independent approval. The old record never leaves the issuer.
    subject = replace(issuer.grant.subject, pairing=fingerprint(["test", REF, "new-device-ref", "fresh-pair"]),
                      backend_login_device=host.client.session.device_id)
    issuer.grant = replace(issuer.grant, revision=str(uuid4()), subject=subject)
    reply = host.call("bluetooth/authorize", issuer.local_request("continue"), token="fresh-pair")
    assert issuer.native_redeem(reply)
    assert issuer.existing is original
    assert not {"account", "vin", "previous", "target", "device"} & reply.keys()


@pytest.mark.parametrize("changes", [{"account": "other-subaccount"}, {"target": "phone-b"}, {"vin": "other-vin"},
                                     {"active": False}, {"active": 1}, {"shared": False}, {"share_until": 1},
                                     {"share_until": False}, {"valid_until": 1}, {"valid_until": 0}])
def test_refuse_incompatible_issuer_record_without_changing_original(tmp_path, changes):
    host, issuer = vehicle_host(tmp_path)
    original = issuer.existing = replace(issuer.previous_key(), **changes)
    with denied("forbidden"):
        host.call("bluetooth/authorize", issuer.local_request("continue"))
    assert issuer.existing is original
    assert issuer.calls.count("approve") == 1


def test_changed_consent_stops_before_approval(tmp_path):
    host, issuer = vehicle_host(tmp_path)
    request = issuer.local_request("enroll")
    issuer.grant = replace(issuer.grant, revision=str(uuid4()))
    with denied("forbidden"):
        host.call("bluetooth/authorize", request)
    assert not issuer.receipts
    assert "approve" not in issuer.calls


def test_missing_grant_cannot_consume_an_issuer_request(tmp_path):
    host, issuer = vehicle_host(tmp_path)
    request = issuer.local_request("enroll")
    del request["grant_id"]
    with denied("invalid_format"):
        host.call("bluetooth/authorize", request)
    assert "approve" not in issuer.calls
