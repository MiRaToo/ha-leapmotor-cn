"""The shared LeapMore v1 boundary for HA and standalone deployments.

Hosts authenticate devices and resolve *loaded*, VIN-bound coordinators. This
module intersects those grants with the current cloud authorization. No client
can select an upstream method, account, URL, credential or command number.
"""
from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
import time

from .app_bluetooth import BluetoothApprovals, KeyIssuer
from .app_diagnostics import RecentRequests, summary
from .app_journal import Journal
from .app_phone_keys import PROTOCOL as PHONE_PROTOCOL, PhoneApprovals
from .app_models import (AppError, Binding, HISTORY_SCOPES, SCOPES, VIEW_SECONDS, coalesce, fields, now_ms,
                         project_state, project_vehicle, recording_status, require, uuid)

OPERATIONS = frozenset({
    "info", "vehicles", "state", "capabilities", "settings/powertrain", "devices/access", "diagnostics/read_identity", "diagnostics/summary",
    "bluetooth/status", "bluetooth/authorize", "bluetooth/complete", "plans/charge", "plans/preheat", "plans/preparation",
    "control/verify", "control/submit", "control/status", "control/charge-plan",
    "statistics/energy", "statistics/mileage-days", "statistics/mileage-summary",
    "statistics/lifetime", "statistics/rank", "statistics/composition", "statistics/weekly",
    "statistics/charges", "statistics/fuel",
    "media/pictures", "media/manifest", "media/packages", "media/parking",
})


BACKEND_VERSION = json.loads(Path(__file__).with_name("manifest.json").read_text(encoding="utf-8"))["version"]


class AppService:
    def __init__(self, instance_id: str, journal_path: str | Path,
                 resolve: Callable[[str], Awaitable[list[Binding]]], *, journal=None,
                 deployment: str = "ha", managed_updates: bool = False,
                 key_issuer: KeyIssuer | None = None, phone_provider=None, phone_registered=None,
                 resolve_access: Callable[[str], Awaitable[list[Binding]]] | None = None):
        self.instance_id = instance_id
        self.deployment = deployment
        self.managed_updates = managed_updates
        self.resolve = resolve
        self._resolve_access = resolve_access
        self.journal_path = Path(journal_path)
        self.journal = journal
        self._bluetooth = BluetoothApprovals(key_issuer)
        self._recent = RecentRequests()
        self._phones = PhoneApprovals(journal or Journal(self.journal_path), phone_provider, phone_registered) if phone_provider else None
        self._controls = None
        self._queries = None
        self._packages = None
        self._inflight: dict[tuple, asyncio.Task] = {}
        self._history_readers: dict[int, set[Callable]] = {}

    async def _bindings(self, token, *, device_access=False):
        require(isinstance(token, str) and 0 < len(token) <= 512, "unauthorized")
        # A standalone host may have the pairing database before any car is
        # online. A local-only view must never reach a vehicle operation.
        local = self._resolve_access if device_access else None
        result = await (local or self.resolve)(token)
        if self._packages is not None and local is None:
            self._packages.observe_devices(token, result or ())
        require(result, "unauthorized")
        require(len({b.device_id for b in result}) == 1 and result[0].device_id, "unauthorized")
        history_only = result[0].history_only
        require(type(history_only) is bool and all(b.history_only is history_only for b in result),
                "unauthorized")
        if history_only:
            result = [replace(b, scopes=b.scopes & HISTORY_SCOPES) for b in result
                      if {"state", "mileage"} <= b.scopes]
            require(result, "forbidden")
        refs, vins = set(), set()
        for b in result:
            vin = str(b.coordinator.vin or "").strip().upper()
            require(vin and b.vehicle_ref and b.vehicle_ref not in refs and vin not in vins,
                    "vehicle_unavailable")
            refs.add(b.vehicle_ref)
            vins.add(vin)
        return result

    async def _check(self, token, old, vin):
        current = next((b for b in await self._bindings(token) if b.vehicle_ref == old.vehicle_ref), None)
        require(current and current.device_id == old.device_id and current.history_only == old.history_only
                and current.coordinator.vin == vin, "unauthorized")
        require(current.coordinator is old.coordinator, "unavailable")
        # An in-flight request can lose a grant without losing its device session.
        require(current.scopes >= old.scopes, "forbidden")
        require(current.phone_key == old.phone_key, "unauthorized")

    @staticmethod
    def _source(c):
        return getattr(c, "app_auth_source", None) or getattr(c, "_auth_context", None) or c

    async def _account_vehicles(self, c):
        self._check_cooldown(c)
        source = self._source(c)

        async def fetch():
            items = None
            try:
                if hasattr(c, "async_app_vehicles"):
                    items = await c.async_app_vehicles()
                else:
                    items = await asyncio.to_thread(c.client.get_vehicle_list)
                return items
            finally:
                # A second phone may observe a revocation while the first one
                # is waiting for disk. Notify pending readers even on failure.
                for observe in self._history_readers.get(id(source), ()):
                    observe(items)
                if self._packages is not None:
                    self._packages.observe_account(source, items)

        return await coalesce(self._inflight, (id(source), "grants"), fetch)

    @staticmethod
    def _project(b: Binding, items):
        c = b.coordinator
        matches = [v for v in items if str(v.vin).strip().upper() == c.vin.upper()]
        require(len(matches) == 1, "upstream_auth" if not items and c.session_problem else "vehicle_unavailable")
        current = matches[0]
        previous = getattr(c, "vehicle", None)
        if previous is not None:
            require(previous.vin.upper() == c.vin.upper() and previous.source == current.source
                    and (not previous.car_id or current.car_id == previous.car_id), "vehicle_unavailable")
        return project_vehicle(b, current)

    async def _vehicle(self, b: Binding):
        return self._project(b, await self._account_vehicles(b.coordinator))

    async def _history(self, b, params, method, vehicle, items, check):
        """Observe overlapping authorization changes without reusing a previous grant."""
        from .app_history import history_request

        scopes = b.scopes & SCOPES
        if not vehicle["grants"]["location"] or params.get("omit_location") is True:
            scopes = scopes - {"location"}
        invalidated = False

        def observe(current):
            nonlocal invalidated
            try:
                grants = self._project(b, current)["grants"]
                if not grants["mileage"] or ("location" in scopes and not grants["location"]):
                    invalidated = True
            except Exception:
                invalidated = True

        source = id(self._source(b.coordinator))
        readers = self._history_readers.setdefault(source, set())
        readers.add(observe)

        async def perform(waited=False):
            await check(upstream=waited)
            require(not invalidated and vehicle["grants"]["mileage"], "forbidden")
            return await history_request(method, params, [replace(b, scopes=scopes)])

        try:
            poll = getattr(b.coordinator, "_poll", None) if method == "trips/end" else None
            if poll is None:
                result = await perform()
            else:
                # Closing a drive, linking its last sample and writing its
                # summaries must be serialized with the standalone recorder.
                waited = poll.locked()
                async with poll:
                    result = await perform(waited)
            await check()
            observe(items)
            require(not invalidated, "forbidden")
            return result
        finally:
            readers.remove(observe)
            if not readers:
                self._history_readers.pop(source, None)

    @staticmethod
    def _check_cooldown(c):
        require(getattr(c, "_rate_limited_until", 0) <= time.time(), "rate_limited")

    async def handle(self, operation: str, params: dict, token: str):
        """Return the native operation result. Only AppError.code may cross a transport."""
        active = None
        trace, outcome = None, "ok"
        try:
            require(isinstance(params, dict) and isinstance(operation, str))
            require(operation in OPERATIONS or operation.startswith("history/"), "unsupported")
            bindings = await self._bindings(token, device_access=operation == "devices/access")
            if bindings[0].history_only:
                from .app_history import HISTORY_READ_OPERATIONS
                require(operation in ("info", "vehicles", "diagnostics/summary") or (
                    operation.startswith("history/") and operation.removeprefix("history/") in HISTORY_READ_OPERATIONS
                ), "forbidden")
            if operation == "info":
                fields(params)
                # Report only the scoped protocol. Eligibility and expiry must
                # still be checked for the selected vehicle via bluetooth/status.
                paired = self._phones and self._bluetooth.issuer is None and any(
                    not b.history_only and b.phone_key and {"control", "bluetooth", "bluetooth_key"} <= b.scopes
                    for b in bindings)
                return {
                    "instance_id": self.instance_id, "protocol_version": 1,
                    "backend_version": BACKEND_VERSION, "deployment": self.deployment,
                    "managed_updates": self.managed_updates,
                    "min_protocol_version": 1, "bluetooth_enrollment": PHONE_PROTOCOL if paired else "unsupported",
                    "upstream_auth_required": any(bool(b.coordinator.session_problem) for b in bindings),
                    "archive_ready": all(bool(getattr(getattr(b.coordinator, "sync_archive", None),
                                                       "ready", False)) for b in bindings),
                    "collecting": any("mileage" in b.scopes and recording_status(b.coordinator)["collecting"] is True
                                      for b in bindings),
                }
            if operation == "vehicles":
                fields(params)
                results = []
                unavailable = None
                visible = [b for b in bindings if "state" in b.scopes]
                # Schedule together so multiple VINs under the same account
                # use one fresh list, retaining each device's per-VIN scope.
                projections = await asyncio.gather(*(self._vehicle(b) for b in visible),
                                                   return_exceptions=True)
                for binding, result in zip(visible, projections):
                    active = binding.coordinator
                    if isinstance(result, AppError) and result.code in ("forbidden", "vehicle_unavailable"):
                        unavailable = result
                    elif isinstance(result, BaseException):
                        raise result
                    else:
                        results.append(result)
                if not results:
                    raise unavailable or AppError("forbidden")
                for vehicle in results:
                    binding = next(b for b in bindings if b.vehicle_ref == vehicle["id"])
                    await self._check(token, binding, vehicle["vin"])
                    if (self._phones and self._bluetooth.issuer is None
                            and binding.phone_key and not binding.history_only
                            and {"control", "bluetooth", "bluetooth_key"} <= binding.scopes):
                        vehicle["backendAccess"]["keyRecovery"] = "manual-v1"
                        vehicle["backendAccess"]["keyValidity"] = "vehicle-v1"
                        if self._phones.supports_discovery:
                            vehicle["backendAccess"]["keyDiscovery"] = "corebluetooth-v1"
                    if vehicle["grants"]["mileage"]:
                        vehicle["recording"] = recording_status(binding.coordinator)
                return results

            ref = params.get("vehicle_ref")
            require(isinstance(ref, str) and ref, "vehicle_unavailable")
            b = next((b for b in bindings if b.vehicle_ref == ref), None)
            require(b, "vehicle_unavailable")
            active = b.coordinator
            group = operation.split("/")[0]
            scope = {"control": "control", "statistics": "mileage", "media": "media",
                     "bluetooth": "bluetooth", "history": "mileage", "settings": "mileage"}.get(group, "state")
            require({"state", scope} <= b.scopes, "forbidden")
            if operation == "diagnostics/summary":
                fields(params, ("vehicle_ref",))
                # Refresh only the authorization list, never wake the vehicle, start a
                # foreground poll or request a key to diagnose a failure.
                vin = active.vin
                vehicle, code = None, "ok"
                try:
                    async with asyncio.timeout(2.5):
                        vehicle = await self._vehicle(b)
                except TimeoutError:
                    code = "timeout"
                except AppError as error:
                    code = error.code
                except Exception:
                    code = "unavailable"
                await self._check(token, b, vin)
                if vehicle is not None and vehicle["shareExpiresAt"] and vehicle["shareExpiresAt"] <= now_ms():
                    vehicle, code = None, "forbidden"
                return summary(b, vehicle, code, self._recent.read(b, token))
            if operation == "state" and "end_view" in params:
                # Do not consult the cloud just to stop a local high-frequency view.
                fields(params, ("vehicle_ref", "end_view"))
                view = uuid(params["end_view"])
                if views := getattr(active, "app_views", None):
                    views.update(b.device_id, view, leave=True)
                return {"ended": True}
            if operation == "devices/access":
                # Report only this device's administrative switch. This is not a
                # vehicle grant and cannot authorize a read, a command or a key.
                fields(params, ("vehicle_ref",))
                return {"vehicleId": b.vehicle_ref, "control": "control" in b.scopes}
            trace = self._recent.start(operation, b, token, params)
            if operation in ("bluetooth/authorize", "bluetooth/complete"):
                if self._bluetooth.issuer is None:
                    require(self._phones and "bluetooth_key" in b.scopes and b.phone_key, "unsupported")
                elif operation == "bluetooth/complete":
                    raise AppError("unsupported")
                require("control" in b.scopes, "forbidden")
            if operation == "media/packages" and len(params) > 1:
                from .app_queries import PackageDelivery
                if self._packages is None:
                    self._packages = PackageDelivery()
                vin = active.vin

                async def authorize(*, upstream):
                    # Every chunk checks the host's current device grant and
                    # cooldown. Only a short-lived transfer may reuse its
                    # verified upstream vehicle list between these checks.
                    await self._check(token, b, vin)
                    self._check_cooldown(active)
                    if not upstream:
                        return None, None
                    items = await self._account_vehicles(active)
                    projection = self._project(b, items)
                    await self._check(token, b, vin)
                    self._check_cooldown(active)
                    return projection, items

                return await self._packages.request(params, b, token, self._source, authorize)
            if group == "history":
                from .app_history import HISTORY_OPERATIONS
                method = operation.removeprefix("history/")
                require(method in HISTORY_OPERATIONS, "unsupported")
            if trace:
                trace.enter("profile")
            items = await self._account_vehicles(active)
            vehicle = self._project(b, items)
            if trace:
                trace.enter("service")

            async def check(*, upstream=False):
                await self._check(token, b, vehicle["vin"])
                if upstream:
                    # A PIN check or queue wait may outlive a cloud share. Revalidate
                    # all fields that were used to authorize or encode this command.
                    latest = await self._vehicle(b)
                    await self._check(token, b, vehicle["vin"])
                    keys = ("carType", "shared", "shareExpiresAt", "commandRights", "grants",
                            "abilities", "abilitySource", "seatLayout", "hvac")
                    require(all(vehicle.get(k) == latest.get(k) for k in keys), "forbidden")
                require(not vehicle["shareExpiresAt"] or vehicle["shareExpiresAt"] > now_ms(), "forbidden")
                self._check_cooldown(b.coordinator)

            async def refresh():
                await check()
                if getattr(active, "_waf_blocked_until", 0) > time.time():
                    raise AppError("waf_blocked")
                if hasattr(active, "refresh_with_grants"):
                    async def read():
                        await active.refresh_with_grants(items)
                else:
                    read = getattr(active, "async_app_refresh", active.async_refresh)
                await coalesce(self._inflight, (id(active), "state"), read)
                await check()

            if group == "history":
                return await self._history(b, params, method, vehicle, items, check)
            await check()
            if scope in ("control", "mileage"):
                require(vehicle["grants"][scope], "forbidden")
            body = {k: v for k, v in params.items() if k != "vehicle_ref"}
            if operation == "settings/powertrain":
                # Only complete control + mileage pairings may edit this VIN's recorder.
                fields(body, ("preference", "expected"))
                require(vehicle.get("powertrainWritable") is True and not b.history_only, "forbidden")
                require(all(body[k] in ("auto", "bev", "reev") for k in ("preference", "expected")))
                require(active.energy_pref() == body["expected"], "conflict")
                if body["preference"] != body["expected"]:
                    active.set_powertrain(body["preference"])
                result = {"preference": active.energy_pref()}
            elif operation == "state":
                fields(body, optional=("refresh", "view_id"))
                require(type(body.get("refresh", False)) is bool)
                due = getattr(active, "app_refresh_due", active.state is None)
                if "view_id" in body:
                    view = uuid(body["view_id"])
                    views = getattr(active, "app_views", None)
                    require(views is not None, "unsupported")
                    first = views.update(b.device_id, view)
                    age = now_ms() - (getattr(active, "app_received_at", None) or 0)
                    # Start with a recent sample. Thereafter the native scheduler
                    # owns the cadence. A stalled timer can recover on a later read.
                    if views.active and not getattr(active, "car_state_problem", None):
                        manual_only = getattr(active, "app_recording_enabled", None) is False
                        stale_ms = getattr(active, "app_view_seconds", VIEW_SECONDS) * 1000
                        if not (first or manual_only):
                            # Give the regular timer half an interval of jitter.
                            stale_ms += stale_ms // 2
                        due = (active.state is None or age < 0 or age >= stale_ms
                               or getattr(active, "app_frame_in_flight", False))
                if body.get("refresh") or due:
                    await refresh()
                    # An in-flight refresh may have overlapped a shared-vehicle
                    # permission change. Never project that frame with old grants.
                    vehicle = await self._vehicle(b)
                result = project_state(b, vehicle)
            elif operation == "capabilities":
                from .app_commands import capabilities
                fields(body)
                result = capabilities(b, vehicle)
            elif group == "bluetooth":
                approvals = self._phones if self._phones and self._bluetooth.issuer is None else self._bluetooth
                extra = {"trace": trace} if approvals is self._phones else {}
                result = await approvals.request(operation, body, self.instance_id, b, token, vehicle, check, **extra)
                if operation == "bluetooth/status" and result.get("reason"):
                    outcome = result["reason"]
            elif operation == "diagnostics/read_identity":
                fields(body, optional=("identity",))
                require(body.get("identity", "vehicle") in ("login", "vehicle"))
                session = b.coordinator.client.session
                login, owner = getattr(session, "account_id", ""), getattr(session, "user_id", "")
                matches = bool(login and owner and str(login) == str(owner))
                # The host owns the account. A phone cannot switch its session identity.
                require(body.get("identity", "vehicle") == "vehicle" or matches, "unsupported")
                result = {"identity": body.get("identity", "vehicle"), "matches": matches,
                          "region": "regional" if getattr(b.coordinator.client, "_t03_state_paths", {}).get(
                              vehicle["vin"]) else "default"}
            elif group in ("control", "plans"):
                from .app_commands import ControlService
                from .app_journal import fingerprint
                if self._controls is None:
                    self._controls = ControlService(self.journal_path, journal=self.journal)
                # A new pairing must not inherit earlier receipts if a phone
                # reuses its UUID. Keep only a grant-specific opaque journal key.
                grant = replace(b, device_id=fingerprint([b.device_id, token]))
                result = await self._controls.request(operation, body, grant, vehicle, check, refresh)
            else:
                from .app_queries import Queries
                if self._queries is None:
                    self._queries = Queries()
                result = await self._queries.request(operation, body, b, vehicle, check)
            if trace:
                trace.enter("response")
            await check()
            return result
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except AppError as error:
            outcome = error.code
            if trace and error.signature_field and operation == "bluetooth/complete":
                outcome = "bluetooth_signature"
                trace.row["field"] = error.signature_field
            if error.code == "waf_blocked":
                # v1 clients already understand rate_limited. Do not feed a
                # signal-only cooldown back into account-wide rate limiting.
                raise AppError("rate_limited") from None
            if (error.code == "rate_limited" and active is not None
                    and getattr(active, "_rate_limited_until", 0) <= time.time()
                    and hasattr(active, "_enter_rate_limit")):
                active._enter_rate_limit("LeapMore 云端接口限流")
            raise
        except Exception:
            outcome = "unavailable"
            raise AppError("unavailable") from None
        finally:
            if trace:
                self._recent.finish(trace, outcome)
