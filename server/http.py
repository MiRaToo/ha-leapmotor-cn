"""Small authenticated HTTP boundary. No upstream request body or exception enters a log."""
from __future__ import annotations

import asyncio
from collections import defaultdict, deque
import hmac
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import time

from aiohttp import web

from .backup import MAX_BYTES, restore
from .leap.app_history import HISTORY_OPERATIONS
from .leap.app_models import AppError, fields, require
from .leap.app_service import OPERATIONS
from .runtime import Runtime
from .storage import Config, digest

_ASSETS = Path(__file__).with_name("static")
_COMMANDS = OPERATIONS | {"pair", "devices/revoke"} | {"history/" + op for op in HISTORY_OPERATIONS}
_RUNTIME = web.AppKey("runtime", Runtime)
_APP_AUTH = "X-LeapMore-Authorization"
_HEADERS = {
    "Cache-Control": "private, no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; "
                               "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
    "X-Frame-Options": "DENY",
}
_STATUS = {"unauthorized": 401, "forbidden": 403, "history_only": 403, "upstream_auth": 409, "unsupported": 404,
           "rate_limited": 429, "waf_blocked": 429, "delivery_unknown": 502, "unavailable": 503, "archive_unavailable": 503,
           "bluetooth_not_sent": 503,
           "upstream_unavailable": 503, "update_unavailable": 503, "update_conflict": 409,
           "busy_recording": 409, "insufficient_space": 507, "invalid_update": 422,
           "not_found": 404, "conflict": 409, "expired": 410, "vehicle_unavailable": 409}


class Limits:
    """Bounded process-local windows. Do not trust an arbitrary forwarded client IP."""

    def __init__(self):
        self.windows = defaultdict(deque)

    def take(self, key, limit, window=60):
        now = time.monotonic()
        if len(self.windows) >= 2048:
            self.windows = defaultdict(deque, {k: v for k, v in self.windows.items()
                                               if v and v[-1] > now - 600})
            require(key in self.windows or len(self.windows) < 2048, "rate_limited")
        queue = self.windows[key]
        while queue and queue[0] <= now - window:
            queue.popleft()
        require(len(queue) < limit, "rate_limited")
        queue.append(now)


def _json(data, status=200):
    return web.Response(body=json.dumps(data, ensure_ascii=False, allow_nan=False,
                                        separators=(",", ":")).encode(),
                        status=status, content_type="application/json")


def _object(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs))
    return obj


def _invalid(*_):
    raise AppError("invalid_format")


async def _params(request):
    require(request.content_type == "application/json" and not request.query)
    require(not request.headers.get("Content-Encoding"))
    try:
        data = json.loads(await request.read(), object_pairs_hook=_object, parse_constant=_invalid)
    except (ValueError, UnicodeError, RecursionError, web.HTTPRequestEntityTooLarge):
        raise AppError("invalid_format") from None
    require(isinstance(data, dict))
    return data


def _token(request, studio_proxy: bool) -> str | None:
    """None means no app header. Invalid headers must also block pairing."""
    standard = request.headers.getall("Authorization", [])
    specific = request.headers.getall(_APP_AUTH, [])
    if len(standard) > 1 or len(specific) > 1:
        return ""
    # A Studio gateway can insert its own Authorization. Only the operator
    # can select this mode, and gateway credentials are never app credentials.
    if not studio_proxy:
        if standard and specific and standard != specific:
            return ""
        specific = specific or standard
    if not specific:
        return None
    match = re.fullmatch(r"Bearer ([A-Za-z0-9_.~-]{24,512})", specific[0])
    return match[1] if match else ""


def create_app(config: Config, *, polling=True):
    limits = Limits()
    proxy = os.environ.get("LEAPMORE_STUDIO_PROXY", "0")
    if proxy not in ("0", "1"):
        raise ValueError("LEAPMORE_STUDIO_PROXY 必须为 0 或 1")
    studio_proxy = proxy == "1"
    auth_hint = {"auth_header": _APP_AUTH} if studio_proxy else {}

    @web.middleware
    async def boundary(request, handler):
        origin = request.headers.get("Origin")
        test = bool(config.simulation and config.test_origin and origin == config.test_origin
                    and request.path.startswith("/api/v1/"))
        try:
            if test and request.method == "OPTIONS":
                reply = web.Response(status=204)
            elif request.path.startswith(("/api/v1/", "/admin/v1/")) and request.path not in (
                    "/admin/v1/backup", "/admin/v1/restore"):
                with request.app[_RUNTIME].activity():
                    reply = await handler(request)
            else:
                reply = await handler(request)
        except AppError as err:
            reply = _json({"error": err.public_error()}, _STATUS.get(err.code, 400))
        except web.HTTPException as exc:
            reply = _json({"error": {"code": "unsupported"}}, exc.status)
        except Exception:
            reply = _json({"error": {"code": "unavailable"}}, 503)
        reply.headers.update(_HEADERS)
        if studio_proxy and request.path == "/" and reply.content_type == "text/html":
            # ModelScope presents even the private space inside its own iframe.
            # Only the document needs to be framed, never other Studio origins.
            reply.headers.pop("X-Frame-Options", None)
            reply.headers["Content-Security-Policy"] = _HEADERS["Content-Security-Policy"].replace(
                "frame-ancestors 'none'", "frame-ancestors https://www.modelscope.cn https://modelscope.cn")
        if test:
            reply.headers.update({"Access-Control-Allow-Origin": config.test_origin, "Vary": "Origin",
                                  "Access-Control-Allow-Methods": "POST, OPTIONS",
                                  "Access-Control-Allow-Headers": f"Authorization, {_APP_AUTH}, Content-Type"})
        return reply

    app = web.Application(middlewares=[boundary], client_max_size=96 * 1024)

    async def lifespan(application):
        rt = Runtime(config)
        application[_RUNTIME] = rt
        try:
            await rt.start(polling=polling)
            rt.updates.ready()
            yield
        finally:
            await rt.close()

    async def asset(request):
        filename = request.match_info.get("asset", "index.html")
        require(filename in ("index.html", "admin.js", "admin.css"), "not_found")
        body = (_ASSETS / filename).read_bytes()
        if studio_proxy and filename == "index.html":
            body = body.replace(b"<html ", b'<html data-studio="1" ', 1)
        return web.Response(body=body,
                            content_type={"html": "text/html", "css": "text/css",
                                          "js": "text/javascript"}[filename.split(".")[-1]],
                            charset="utf-8")

    async def health(request):
        ready = request.app[_RUNTIME].archive.ready
        return _json({"ready": ready, **auth_hint}, 200 if ready else 503)

    async def service(request):
        rt = request.app[_RUNTIME]
        op = request.match_info["operation"]
        require(op in _COMMANDS, "unsupported")
        token = _token(request, studio_proxy)
        if op == "pair":
            limits.take("pair", 15)
            require(token is None, "unauthorized")
            result = rt.db.pair(await _params(request))
            result.update(auth_hint)
        else:
            require(token, "unauthorized")
            try:
                # Check or revoke a local grant even before the first successful cloud list.
                if op == "devices/revoke":
                    grants = rt.db.resolve(token, rt.vehicles)
                elif op == "devices/access":
                    grants = await rt.resolve_access(token)
                else:
                    grants = await rt.resolve(token)
            except AppError:
                limits.take("invalid", 60)
                raise
            if op != "devices/revoke":
                require(grants, "vehicle_unavailable")
            identifier = digest(token)
            limits.take(("device", identifier), 1200)
            if op in ("bluetooth/authorize", "bluetooth/complete"):
                limits.take(("phone", identifier), 10)
            if op in ("control/verify", "control/submit"):
                limits.take(("control", identifier), 12)
            params = await _params(request)
            if op.startswith("media/"):
                # A pair of 32 MiB packages needs 128 pages. Only an existing,
                # offset-bound transfer can use the larger read-only window.
                if (op == "media/packages" and params.get("delivery") == "chunks-v1"
                        and type(params.get("offset")) is int and params["offset"] > 0
                        and isinstance(params.get("transfer_id"), str)
                        and re.fullmatch(r"[a-f0-9]{32}", params["transfer_id"])):
                    limits.take(("media-pages", identifier), 384)
                else:
                    limits.take(("media", identifier), 40)
            if op == "devices/revoke":
                result = rt.db.revoke(params, token)
            else:
                result = await rt.service.handle(op, params, token)
        return _json({"result": result})

    maintenance = asyncio.Lock()

    async def transfer(request, rt, method):
        require(not maintenance.locked(), "rate_limited")
        limits.take("storage", 6, 600)
        async with maintenance:
            with TemporaryDirectory(dir=config.directory, prefix=".transfer-") as scratch:
                path = Path(scratch) / "records.leapmore-backup"
                if method == "restore":
                    require(request.content_type == "application/octet-stream" and not request.query and
                            not request.headers.get("Content-Encoding") and request.content_length is not None and
                            0 < request.content_length <= MAX_BYTES)
                    async with asyncio.timeout(600):
                        with path.open("xb") as output:
                            async for chunk in request.content.iter_chunked(256 * 1024):
                                await asyncio.to_thread(output.write, chunk)
                    try:
                        ref = await asyncio.to_thread(restore, config, path)
                    except Exception:
                        raise AppError("invalid_backup") from None
                    return _json({"result": {"restore_id": ref}})
                require(await _params(request) == {"confirm": "export"})
                await rt.export(path)
                reply = web.StreamResponse(headers={**_HEADERS, "Content-Type": "application/octet-stream",
                    "Content-Disposition": 'attachment; filename="records.leapmore-backup"',
                    "Content-Length": str(path.stat().st_size)})
                await reply.prepare(request)
                with path.open("rb") as source:
                    while chunk := await asyncio.to_thread(source.read, 256 * 1024):
                        await reply.write(chunk)
                await reply.write_eof()
                return reply

    async def manage(request):
        if not hmac.compare_digest(_token(request, studio_proxy) or "", config.admin):
            limits.take("admin-auth", 12)
            raise AppError("unauthorized")
        method = request.match_info["operation"]
        limits.take("admin", 120)
        if method in ("prepare", "updates"):
            limits.take("updates", 12, 600)
        if method in ("login", "sms"):
            limits.take("login", 5, 600)
        rt = request.app[_RUNTIME]
        if method in ("backup", "restore"):
            return await transfer(request, rt, method)
        return _json({"result": await rt.admin(method, await _params(request))})

    app.cleanup_ctx.append(lifespan)
    app.router.add_get("/", asset)
    app.router.add_get("/healthz", health)
    app.router.add_get("/{asset:admin[.](?:js|css)}", asset)
    app.router.add_post("/api/v1/{operation:.+}", service)
    app.router.add_post("/admin/v1/{operation:[a-z]+}", manage)
    return app
