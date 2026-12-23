"""Direct IPv4 transport for explicitly enrolled LeapMore devices.

Only authenticated application messages enter the replay journal. HA credentials,
vehicle data and device keys never enter it. HTTP itself remains unprotected.
"""
from __future__ import annotations

import asyncio
import base64
from contextlib import closing
from dataclasses import dataclass
import hmac
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .app_models import AppError, fields, now_ms, require

PATH = "/api/leapmotor/lan/v1"
MAX_BODY = 160 * 1024
MAX_REPLY = 12 * 1024 * 1024
WINDOW_MS = 90_000
_FORBIDDEN = {
    "authorization", "proxy-authorization", "cookie", "x-ha-access", "x-ha-auth",
    "x-auth-token", "x-access-token", "x-api-key", "forwarded", "x-forwarded",
    "via", "x-real-ip", "x-client-ip", "true-client-ip", "cf-connecting-ip",
    "x-cluster-client-ip", "client-ip", "x-rewrite-url", "content-encoding",
    "x-http-method-override", "upgrade",
}
_FORBIDDEN_PREFIX = ("x-forwarded-", "x-original-", "x-envoy-", "x-proxy-", "proxy-", "x-auth-")
_ID = re.compile(r"[a-f0-9]{32}")
_KEY = re.compile(r"[a-f0-9]{64}")
_INVITE = re.compile(r"lmi1\.([a-f0-9]{32})\.([a-f0-9]{64})")
_HOST = re.compile(r"([0-9.]+)(?::([1-9][0-9]{0,4}))?")


@dataclass(frozen=True, repr=False, slots=True)
class Credential:
    public_id: str
    key: bytes
    invitation: bool = False

    @property
    def token(self):
        return ("lmi1" if self.invitation else "lmd1") + "." + self.public_id + "." + self.key.hex()


def new_invitation():
    return Credential(secrets.token_hex(16), AESGCM.generate_key(bit_length=256), True).token


def invitation(code):
    match = _INVITE.fullmatch(code)
    require(match)
    return Credential(match[1], bytes.fromhex(match[2]), True)


def device_key(master, public_id):
    require(isinstance(master, str) and _KEY.fullmatch(master) and _ID.fullmatch(public_id), "unavailable")
    key = hmac.digest(bytes.fromhex(master), b"LeapMore/lan/v1/device/" + public_id.encode("ascii"), "sha256")
    return Credential(public_id, key)


def _direct(request, allow_loopback):
    """Use the TCP endpoints and original Host, never forwarded address overrides."""
    require(request.method == "POST" and request.raw_path == PATH and request.scheme == "http")
    require(request.content_type == "application/json" and
            (request.content_length is None or 0 < request.content_length <= MAX_BODY))
    hosts = []
    types = 0
    for name, value in request.raw_headers:
        name = name.decode("ascii").lower().replace("_", "-")
        require(name not in _FORBIDDEN and not name.startswith(_FORBIDDEN_PREFIX))
        if name == "host":
            hosts.append(value.decode("ascii"))
        elif name == "content-type":
            types += 1
    require(len(hosts) == types == 1)
    host = _HOST.fullmatch(hosts[0])
    require(host)
    peer = request.transport.get_extra_info("peername")
    local = request.transport.get_extra_info("sockname")
    client, server = IPv4Address(peer[0]), IPv4Address(local[0])
    require(str(client) == request.remote and str(server) == host[1] and int(host[2] or 80) == local[1])
    if allow_loopback is True and str(client) == str(server) == "127.0.0.1":
        return
    # Network membership is not proof of identity. Allow routed VPN subnets,
    # while retaining the direct socket/Host checks and authenticated envelope.
    for address in (client, server):
        require(0 < address.packed[0] < 224 and not address.is_loopback and not address.is_link_local)


def _object(pairs):
    unique = dict(pairs)
    require(len(unique) == len(pairs))
    return unique


def _invalid_constant(_value):
    raise ValueError("invalid_format")


def _json(raw):
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_object, parse_constant=_invalid_constant)


def _encode(raw):
    return base64.b64encode(raw).decode("ascii")


def _decode(value):
    require(isinstance(value, str))
    raw = base64.b64decode(value, validate=True)
    require(_encode(raw) == value)
    return raw


def _response(credential, request_iv, message):
    try:
        clear = json.dumps(message, separators=(",", ":"), allow_nan=False, ensure_ascii=False).encode("utf-8")
        require(len(clear) <= MAX_REPLY)
    except (AppError, ValueError, TypeError, RecursionError, OverflowError):
        clear = b'{"error":{"code":"unavailable"}}'
    iv = secrets.token_bytes(12)
    require(_encode(iv) != request_iv, "unavailable")
    aad = f"LeapMore/lan/v1/response/{credential.public_id}/{request_iv}".encode("ascii")
    encrypted = AESGCM(credential.key).encrypt(iv, clear, aad)
    return {"iv": _encode(iv), "data": _encode(encrypted)}


class ReplayJournal:
    """Commit a one-time claim before dispatch, including across restarts and clock rollback."""

    def __init__(self, path):
        self.path = Path(path)
        self._lock = asyncio.Lock()

    def _reserve(self, public_id, nonce, stamp, expected_epoch):
        # Never silently recreate the journal belonging to an existing device key.
        path = self.path
        if not expected_epoch:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(fd)
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and (not expected_epoch or info.st_size), "unavailable")
        uri = path.absolute().as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            if not expected_epoch:
                db.execute("CREATE TABLE IF NOT EXISTS clock (id INTEGER PRIMARY KEY, epoch TEXT, seen_ms INTEGER)")
                db.execute("INSERT OR IGNORE INTO clock VALUES(1,?,0)", (secrets.token_hex(16),))
                db.execute("""CREATE TABLE IF NOT EXISTS receipts (
                    public_id TEXT NOT NULL, nonce BLOB NOT NULL, expires_ms INTEGER NOT NULL,
                    PRIMARY KEY(public_id,nonce)) WITHOUT ROWID""")
                db.execute("CREATE INDEX IF NOT EXISTS expiry ON receipts(expires_ms)")
            row = db.execute("SELECT epoch,seen_ms FROM clock WHERE id=1").fetchone()
            require(row and _ID.fullmatch(row[0]) and (not expected_epoch or row[0] == expected_epoch),
                    "unavailable")
            now = now_ms()
            high = max(row[1], now)
            require(high - WINDOW_MS <= stamp <= now + WINDOW_MS)
            db.execute("DELETE FROM receipts WHERE expires_ms < ?", (high,))
            require(db.execute("SELECT count(*) FROM receipts").fetchone()[0] < 8192, "rate_limited")
            inserted = db.execute("INSERT OR IGNORE INTO receipts VALUES(?,?,?)",
                                  (public_id, nonce, stamp + WINDOW_MS))
            require(inserted.rowcount == 1)
            db.execute("UPDATE clock SET seen_ms=? WHERE id=1", (high,))
            db.commit()
            return row[0]

    async def reserve(self, public_id, nonce, stamp, expected_epoch):
        async with self._lock:
            return await asyncio.to_thread(self._reserve, public_id, nonce, stamp, expected_epoch)


class LanTransport:
    """A bounded JSON transport. Missing or unauthenticated messages get one generic denial."""

    def __init__(self, manager, path):
        self.manager = manager
        self.journal = ReplayJournal(path)
        self.allow_loopback = False
        self._slots = asyncio.Semaphore(12)
        self._replies = asyncio.Semaphore(2)

    async def _receive(self, request):
        _direct(request, self.allow_loopback)
        raw = bytearray()
        async with asyncio.timeout(10):
            async for piece in request.content.iter_chunked(16 * 1024):
                require(len(raw) + len(piece) <= MAX_BODY)
                raw.extend(piece)
        body = _json(raw)
        fields(body, ("id", "iv", "data"))
        ident = body["id"]
        require(isinstance(ident, str) and _ID.fullmatch(ident))
        iv, encrypted = _decode(body["iv"]), _decode(body["data"])
        require(len(iv) == 12 and 16 < len(encrypted) <= MAX_BODY)
        credential, expected_epoch = self.manager.lan_credential(ident)
        aad = f"LeapMore/lan/v1/request/{ident}".encode("ascii")
        clear = AESGCM(credential.key).decrypt(iv, encrypted, aad)
        payload = _json(clear)
        fields(payload, ("ts", "op", "params"))
        stamp = payload["ts"]
        require(type(stamp) is int and abs(stamp - now_ms()) <= WINDOW_MS)
        epoch = await self.journal.reserve(ident, iv, stamp, expected_epoch)
        return credential, body["iv"], epoch, payload

    async def handle(self, request):
        if self._slots.locked():
            return None
        async with self._slots:
            try:
                credential, request_iv, epoch, payload = await self._receive(request)
            except Exception:
                return None
            try:
                op, params = payload["op"], payload["params"]
                require(isinstance(op, str) and isinstance(params, dict))
                result = await self.manager.handle_lan(credential, epoch, op, params)
                message = {"result": result}
            except AppError as err:
                message = {"error": {"code": err.code}}
            except Exception:
                message = {"error": {"code": "unavailable"}}
            async with self._replies:
                return await asyncio.to_thread(_response, credential, request_iv, message)
