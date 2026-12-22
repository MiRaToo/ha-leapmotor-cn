"""Pairing-scoped approvals completed by the registered native installation.

Status never changes state. Authorize returns a short reference only. Completion
requires the device key enrolled with the invitation, a current grant, and a
one-use recipient. The journal contains no vehicle keys or login credentials.
"""
from __future__ import annotations

import asyncio
import base64
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
import hmac
import json
import os
from uuid import UUID, uuid4

from .app_actions import can
from .app_bluetooth import PURPOSES, reference
from .app_journal import fingerprint
from .app_models import AppError, fields, now_ms, require

PROTOCOL = "paired-android-v1"
MAX_LEASE = 24 * 3600 * 1000
RECEIPT_TTL = 50_000


def _url64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _verify(phone_key, body):
    """Verify the one-time recipient and purpose against the original pairing."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, rsa
    try:
        signing = serialization.load_der_public_key(base64.b64decode(phone_key, validate=True))
        require(isinstance(signing, ec.EllipticCurvePublicKey) and isinstance(signing.curve, ec.SECP256R1))
        recipient = serialization.load_der_public_key(base64.b64decode(body["recipient"], validate=True))
        require(isinstance(recipient, rsa.RSAPublicKey) and recipient.key_size in (2048, 3072)
                and recipient.public_numbers().e == 65537)
        signed = "\n".join(["LeapMore/C10/1", body["purpose"], body["request_id"], body["grant_id"],
                            body["receipt_id"], body["previous"], body["recipient"]])
        signing.verify(base64.b64decode(body["signature"], validate=True), signed.encode("ascii"),
                       ec.ECDSA(hashes.SHA256()))
        return recipient
    except Exception:
        raise AppError("forbidden") from None


def _seal(recipient, grant):
    """Compact JWE, RSA-OAEP-256 and A256GCM. No plaintext bridge or WS payload."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    header = _url64(b'{"alg":"RSA-OAEP-256","enc":"A256GCM"}')
    cek = AESGCM.generate_key(bit_length=256)
    iv = os.urandom(12)
    wrapped = recipient.encrypt(cek, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()),
                                                 algorithm=hashes.SHA256(), label=None))
    plaintext = json.dumps(grant, separators=(",", ":"), allow_nan=False).encode()
    require(len(plaintext) <= 32 * 1024, "unavailable")
    data = AESGCM(cek).encrypt(iv, plaintext, header.encode("ascii"))
    return ".".join([header, _url64(wrapped), _url64(iv), _url64(data[:-16]), _url64(data[-16:])])


@dataclass(frozen=True, repr=False)
class Subject:
    slot: str
    target: str
    owner: str
    grant_id: str
    share_until: int
    car_type: str

    @classmethod
    def current(cls, instance, b, token, vehicle):
        require(not b.history_only and {"state", "bluetooth", "control", "bluetooth_key"} <= b.scopes
                and b.phone_key and can(vehicle, 110), "forbidden")
        c = b.coordinator
        session = c.client.session
        account, login = session.account_id, session.device_id
        require(not c.session_problem and all(isinstance(s, str) and 0 < len(s) <= 256 and s.strip() == s
                                              and s.isprintable() for s in (account, login)), "upstream_auth")
        vin = vehicle["vin"]
        slot = fingerprint([instance, account, vin])
        target = fingerprint([b.phone_key])
        # A blinded tag lets native code prove a match to a prior, locally
        # authenticated direct record. Never disclose the login identity.
        owner = sha256(("\n".join(("LeapMore/C10/account", b.phone_key, vin, account))).encode()).hexdigest()
        share_until = vehicle["shareExpiresAt"]
        revision = fingerprint([slot, b.vehicle_ref, b.device_id, token, login, target,
                                vehicle["shared"], share_until, PROTOCOL])
        # The legacy v1 identifiers above are wire constants. Preserve existing
        # installations, but reject a vehicle profile change during one approval.
        return cls(slot, target, owner, str(UUID(hex=revision[:32], version=4)), share_until, vehicle["carType"])

    def previous(self, receipt, vehicle):
        role = "shared" if vehicle["shared"] else "owner"
        return sha256(("\n".join(("LeapMore/C10/previous", receipt, self.owner, vehicle["vin"],
                                 role, str(self.share_until)))).encode()).hexdigest()


@dataclass(frozen=True, repr=False)
class Reservation:
    subject: Subject
    request: str
    purpose: str
    expires: int
    deadline: int
    discovery: bool = False


class PhoneApprovals:
    """One enrolled phone per account and vehicle. Never copy an existing key."""

    def __init__(self, journal, provider):
        self.journal, self.provider = journal, provider
        self.receipts: dict[str, Reservation] = {}
        self.inflight = set()
        self.used = {}

    def _slot(self, subject, action="read"):
        # Same DB/key/lifetime as the existing command journal, separate table.
        # Persist a marker before the only call with potentially irreversible effects.
        with closing(self.journal._connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS phone_enrollments (
                       slot TEXT PRIMARY KEY, target TEXT NOT NULL, stage TEXT NOT NULL, updated_ms INTEGER NOT NULL)""")
            if action != "read":
                db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT target,stage FROM phone_enrollments WHERE slot=?", (subject.slot,)).fetchone()
            if row and row[0] != subject.target:
                return "other"
            if action == "read":
                return row[1] if row else "none"
            if action == "start":
                require(row is None, "conflict")
                db.execute("INSERT INTO phone_enrollments VALUES(?,?,?,?)",
                           (subject.slot, subject.target, "submitted", now_ms()))
            elif action == "accepted":
                db.execute("INSERT OR REPLACE INTO phone_enrollments VALUES(?,?,?,?)",
                           (subject.slot, subject.target, "active", now_ms()))
            elif action == "denied":
                db.execute("DELETE FROM phone_enrollments WHERE slot=? AND target=? AND stage='submitted'",
                           (subject.slot, subject.target))
            return action

    async def _record(self, subject, action="read"):
        result = await asyncio.to_thread(self._slot, subject, action)
        require(action == "read" or result == action, "conflict")
        return result

    @property
    def supports_discovery(self):
        return getattr(self.provider, "corebluetooth", False) is True

    async def request(self, operation, body, instance, b, token, vehicle, check, *, trace=None):
        status = operation == "bluetooth/status"
        if status:
            fields(body)
        else:
            require(operation in ("bluetooth/authorize", "bluetooth/complete"), "unsupported")
            fields(body, ("request_id", "grant_id", "purpose") + (("receipt_id", "previous", "recipient", "signature")
                   if operation == "bluetooth/complete" else ()), optional=("discovery",) if operation == "bluetooth/authorize" else ())
            if "discovery" in body:
                require(body["purpose"] == "enroll" and self.supports_discovery
                        and body["discovery"] == "corebluetooth-v1", "unsupported")
            require(type(body["purpose"]) is str and body["purpose"] in PURPOSES
                    and reference(body["request_id"]) and reference(body["grant_id"])
                    and body["request_id"] != body["grant_id"])

        def unavailable(reason):
            require(status, "forbidden")
            return {"door_access": door, "enrollment": "unsupported", "continuation": "unsupported", "reason": reason}

        door = "not_paired" if "control" not in b.scopes else "allowed" if can(vehicle, 110) else "not_granted"
        if door != "allowed":
            return unavailable("device_binding_unverified")
        if "bluetooth_key" not in b.scopes:
            return unavailable("pairing_scope_required")
        if not b.phone_key:
            return unavailable("phone_binding_required")
        if not self.provider.ready(b.coordinator):
            return unavailable("account_unavailable")
        subject = Subject.current(instance, b, token, vehicle)
        current = await self._record(subject)
        if current == "other":
            return unavailable("phone_already_bound")

        async def verify(*, upstream=False):
            await check(upstream=upstream)
            require(subject == Subject.current(instance, b, token, vehicle), "forbidden")
            require(self.provider.ready(b.coordinator), "upstream_auth")

        await verify()
        now = now_ms()
        # A fresh status cannot silently extend a local grant. Only completion
        # can set a native deadline. The hour bucket keeps approval ≤ the offer.
        limit = now - now % 3_600_000 + MAX_LEASE
        until = min(limit, subject.share_until or limit)
        require(now < until, "forbidden")
        if status:
            return {"door_access": door, "delegation": PROTOCOL, "grant_id": subject.grant_id, "valid_until": until,
                    "enrollment": "available" if current == "none" else "unsupported", "continuation": "available"}

        purpose, rid = body["purpose"], body["request_id"]
        require(subject.grant_id == body["grant_id"], "forbidden")
        require(purpose == "continue" or current == "none", "conflict")
        self.receipts = {k: v for k, v in self.receipts.items() if v.expires > now}
        self.used = {k: expiry for k, expiry in self.used.items() if expiry > now}
        require(subject.slot not in self.inflight, "conflict")
        if operation == "bluetooth/authorize":
            require(rid not in self.used and not any(r.subject == subject for r in self.receipts.values()), "conflict")
            require(len(self.used) < 1024 and len(self.receipts) < 64, "rate_limited")
            receipt = str(uuid4())
            expiry = min(until, now + RECEIPT_TTL)
            self.receipts[receipt] = Reservation(subject, rid, purpose, expiry, until, "discovery" in body)
            self.used[rid] = now + 300_000
            return {"purpose": purpose, "grant_id": subject.grant_id, "request_id": rid, "receipt_id": receipt,
                    "expires_at": expiry, "valid_until": until}

        receipt = body["receipt_id"]
        require(reference(receipt) and all(type(body[name]) is str and 0 < len(body[name]) <= limit
                for name, limit in (("recipient", 660), ("signature", 128), ("previous", 64))))
        reservation = self.receipts.get(receipt)
        require(reservation and reservation.subject == subject and reservation.request == rid
                and reservation.purpose == purpose and reservation.expires > now, "forbidden")
        previous = subject.previous(receipt, vehicle) if purpose == "continue" else "-"
        require(hmac.compare_digest(previous.encode(), body["previous"].encode()), "binding_mismatch")
        recipient = await asyncio.to_thread(_verify, b.phone_key, body)
        require(self.receipts.pop(receipt, None) == reservation and subject.slot not in self.inflight, "conflict")
        self.inflight.add(subject.slot)
        try:
            async def confirm(*, upstream=False):
                await verify(upstream=upstream)
                require(now_ms() < reservation.expires, "expired")

            await confirm()
            payload = {"purpose": purpose, "request_id": rid, "grant_id": subject.grant_id, "receipt_id": receipt,
                       "valid_until": reservation.deadline, "expires_at": reservation.expires,
                       "vehicle_ref": b.vehicle_ref, "vin": vehicle["vin"], "shared": vehicle["shared"],
                       "share_until": subject.share_until, "account_tag": subject.owner}
            if purpose == "enroll":
                # Discovery support is fixed at approval. Neither the signed completion
                # nor a renewal can switch an older installation to addressless discovery.
                if trace:
                    trace.enter("configuration")
                extra = {"discovery": True} if reservation.discovery else {}
                prepared = await self.provider.prepare(b.coordinator, vehicle, b.phone_key, **extra)
                if trace:
                    trace.enter("service")
                await confirm(upstream=True)
                await self._record(subject, "start")
                try:
                    await confirm()
                except BaseException:
                    await self._record(subject, "denied")
                    raise
                try:
                    if trace:
                        trace.enter("issue")
                    payload["activation"] = await self.provider.enroll(b.coordinator, vehicle, prepared)
                except AppError as exc:
                    if exc.code in ("forbidden", "upstream_auth", "rate_limited"):
                        await self._record(subject, "denied")
                    raise
            if trace:
                trace.enter("service")
            await confirm(upstream=True)
            if trace:
                trace.enter("envelope")
            sealed = await asyncio.to_thread(_seal, recipient, payload)
            await self._record(subject, "accepted")
            await verify()
            require(now_ms() < reservation.expires, "expired")
            return {"sealed": sealed}
        finally:
            self.inflight.discard(subject.slot)
