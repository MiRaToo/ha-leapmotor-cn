"""Account-side approval for an independently verified phone key request.

The app's BLE driver and the issuer communicate directly. The service sees
opaque references only. Neither a paired phone nor a door grant is an issuer.
The separate paired mobile flow uses app_phone_keys with an explicit
administrator grant. This interface remains for independent issuers.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from .app_actions import can
from .app_journal import fingerprint
from .app_models import AppError, Binding, fields, now_ms, require

PURPOSES = frozenset({"enroll", "continue"})
MAX_HANDOFF_MS = 60_000


@dataclass(frozen=True, slots=True, repr=False)
class KeySubject:
    """All fields are derived on the host. Never serialize this to an app."""
    pairing: str
    account: str
    backend_login_device: str
    vin: str
    shared: bool
    share_until: int


@dataclass(frozen=True, slots=True, repr=False)
class DeviceConsent:
    """Separate, explicit consent for one issuer-verified hardware device."""
    subject: KeySubject
    target: str
    revision: str  # Public, per-pairing UUIDv4, rotated on replacement or withdrawal.
    purposes: frozenset[str]
    expires_at: int


@dataclass(frozen=True, slots=True, repr=False)
class ExistingKey:
    """Issuer-verified record. This is not an assertion supplied by the paired app."""
    account: str
    target: str
    vin: str
    shared: bool
    share_until: int
    valid_until: int
    active: bool


@dataclass(frozen=True, slots=True, repr=False)
class PendingApproval:
    consent: DeviceConsent
    request_id: str
    purpose: str
    receipt_id: str
    expires_at: int
    previous: ExistingKey | None = None


class KeyIssuer(Protocol):
    """Trusted host integration, never selected by the requesting mobile app."""

    async def consent(self, subject: KeySubject) -> DeviceConsent | None:
        """Check current, independent phone consent and issuer support."""
        ...

    async def approve(self, consent: DeviceConsent, request_id: str, purpose: str) -> PendingApproval:
        """Check the issuer's native request, target, role and original key for continuation.

        Atomically consume the pending request at the issuer. Issue no key
        here. The receipt must be one-time, useless without the original
        phone and redeemable only after a fresh authorization check.
        """
        ...


def reference(value) -> bool:
    try:
        return type(value) is str and str(UUID(value)) == value and UUID(value).version == 4
    except ValueError:
        return False


async def _issuer_call(call):
    try:
        return await asyncio.wait_for(call, timeout=10)
    except AppError as exc:
        if exc.code in ("forbidden", "upstream_auth", "rate_limited", "unsupported", "conflict"):
            raise AppError(exc.code) from None
        raise AppError("unavailable") from None
    except Exception:
        raise AppError("unavailable") from None


def _identifier(value):
    return type(value) is str and 0 < len(value) <= 256 and value.strip() == value and value.isprintable()


def _subject(instance: str, b: Binding, token: str, vehicle: dict) -> KeySubject:
    require(not b.history_only and {"bluetooth", "control", "state"} <= b.scopes
            and can(vehicle, 110), "forbidden")
    host = b.coordinator
    session = host.client.session
    account = getattr(session, "account_id", None)
    login_device = getattr(session, "device_id", None)
    require(not host.session_problem and _identifier(account) and _identifier(login_device), "upstream_auth")
    # Never use the vehicle owner ID as the login ID or the HA pairing as
    # the phone hardware ID. Re-pairing invalidates an old consent lookup.
    return KeySubject(fingerprint([instance, b.vehicle_ref, b.device_id, token]), account,
                      login_device, vehicle["vin"], vehicle["shared"], vehicle["shareExpiresAt"])


def _matches(consent, subject):
    return (isinstance(consent, DeviceConsent) and consent.subject == subject
            and _identifier(consent.target) and reference(consent.revision)
            and type(consent.purposes) is frozenset and bool(consent.purposes)
            and consent.purposes <= PURPOSES and type(consent.expires_at) is int
            and now_ms() < consent.expires_at <= 9_007_199_254_740_991
            and (not subject.share_until or now_ms() < subject.share_until))


def _check_previous(result: PendingApproval):
    old, subject = result.previous, result.consent.subject
    if result.purpose == "enroll":
        require(old is None, "conflict")
        return
    # A previous direct enrollment predates the current pairing and backend login.
    # The issuer must positively identify its original phone and active grant.
    require(isinstance(old, ExistingKey) and old.active is True
            and old.target == result.consent.target and old.account == subject.account
            and old.vin == subject.vin and old.shared is subject.shared
            and type(old.share_until) is int and old.share_until == subject.share_until
            and type(old.valid_until) is int and result.expires_at <= old.valid_until <= 9_007_199_254_740_991,
            "forbidden")


class BluetoothApprovals:
    def __init__(self, issuer: KeyIssuer | None):
        self.issuer = issuer
        self._pending: set[KeySubject] = set()

    async def request(self, operation, body, instance, b, token, vehicle, check):
        status = operation == "bluetooth/status"
        if status:
            fields(body)
        else:
            require(operation == "bluetooth/authorize" and self.issuer is not None, "unsupported")
            fields(body, ("request_id", "purpose", "grant_id"))
            require(reference(body["request_id"]) and reference(body["grant_id"])
                    and body["request_id"] != body["grant_id"]
                    and type(body["purpose"]) is str and body["purpose"] in PURPOSES)
        door_access = "not_paired"
        if "control" in b.scopes:
            door_access = "allowed" if can(vehicle, 110) else "not_granted"
        base = {"enrollment": "unsupported", "reason": "device_binding_unverified",
                "continuation": "unsupported", "door_access": door_access}
        if self.issuer is None or door_access != "allowed":
            require(status, "forbidden")
            return base

        subject = _subject(instance, b, token, vehicle)

        async def verify():
            await check(upstream=True)
            require(subject == _subject(instance, b, token, vehicle), "forbidden")

        async def current_consent():
            grant = await _issuer_call(self.issuer.consent(subject))
            await verify()
            return grant if _matches(grant, subject) else None

        if status:
            consent = await current_consent()
            if not consent:
                return base
            return {"door_access": door_access, "delegation": "issuer-v1", "grant_id": consent.revision,
                    "valid_until": min(consent.expires_at, subject.share_until or consent.expires_at),
                    "enrollment": "available" if "enroll" in consent.purposes else "unsupported",
                    "continuation": "available" if "continue" in consent.purposes else "unsupported"}

        require(subject not in self._pending, "conflict")
        self._pending.add(subject)
        try:
            purpose, request_id = body["purpose"], body["request_id"]
            consent = await current_consent()
            # Check the exact approval the phone saw before consuming an issuer request.
            require(consent and consent.revision == body["grant_id"] and purpose in consent.purposes, "forbidden")
            started = now_ms()
            result = await _issuer_call(self.issuer.approve(consent, request_id, purpose))
            require(isinstance(result, PendingApproval) and result.consent == consent
                    and result.request_id == request_id and result.purpose == purpose
                    and reference(result.receipt_id) and result.receipt_id not in (request_id, consent.revision)
                    and type(result.expires_at) is int, "forbidden")
            _check_previous(result)
            require(await current_consent() == consent, "forbidden")
            # Continuing may shorten, but cannot renew, the old authorization.
            valid_until = min(consent.expires_at, subject.share_until or consent.expires_at)
            if result.previous is not None:
                valid_until = min(valid_until, result.previous.valid_until)
            until = min(started + MAX_HANDOFF_MS, valid_until)
            require(started <= now_ms() < result.expires_at <= until, "forbidden")
            # The mobile OS must redeem the reference via the issuer. Do not
            # include the approval object, identities, settings or BLE data.
            return {"request_id": request_id, "purpose": purpose, "receipt_id": result.receipt_id,
                    "expires_at": result.expires_at, "grant_id": consent.revision, "valid_until": valid_until}
        finally:
            self._pending.discard(subject)
