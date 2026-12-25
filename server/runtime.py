"""Device grants, poll scheduling and lifetime management for the standalone service."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from functools import partial
import time
from uuid import uuid4

from .account import Account
from .updates import Updates
from .backup import backup_marker, snapshot, storage_health
from .collector import Collector
from .leap.app_journal import Journal
from .leap.const import MIN_DRIVING_POLL_SECONDS, MIN_POLL_SECONDS
from .leap.app_phone_cloud import CloudPhoneProvider
from .leap.app_models import (AppError, Binding, COMMANDS, SCOPES, fields, now_ms, project_vehicle,
                              recording_pause_reason, require, uuid)
from .leap.app_service import AppService
from .storage import (EDITABLE_SCOPES, Config, Database, ProcessLock, ProtectedArchive, Records,
                      check_installation, finish_write, open_database, pairing_scopes)


@dataclass(frozen=True, slots=True, repr=False)
class _AccessVehicle:
    """A local identity for permission checks, never a live vehicle client."""
    vin: str


def _intervals(values):
    """Validate the complete schedule before changing any active timer."""
    fields(values, ("driving", "parked", "charging", "viewing"))
    parked, charging = values["parked"], values["charging"]
    driving, viewing = values["driving"], values["viewing"]
    require(type(parked) is int and MIN_POLL_SECONDS <= parked <= 3600)
    require(type(driving) is int and MIN_DRIVING_POLL_SECONDS <= driving <= parked)
    require(charging is None or type(charging) is int and MIN_POLL_SECONDS <= charging <= 3600)
    require(viewing is None or type(viewing) is int and MIN_DRIVING_POLL_SECONDS <= viewing <= 3600)
    return dict(values)


class Runtime:
    def __init__(self, config: Config):
        self.config = config
        self.lock = ProcessLock(config.directory)
        try:
            check_installation(config)
            self.db = Database(config, recorder_io=True)
            self.intervals = _intervals(self.db.read("poll_intervals", {
                "driving": config.driving_seconds, "parked": config.parked_seconds,
                "charging": None, "viewing": None,
            }))
            self.account = Account(self.db)
            self.records = Records(self.db)
            self.archive = ProtectedArchive(config.directory / "archive.sqlite", config.key)
            path = config.directory / "commands.sqlite"
            journal = Journal(path, connect=partial(open_database, key=config.key))
            self.updates = Updates(config)
            self.service = AppService(self.db.instance, path, self.resolve, journal=journal,
                                      deployment=self.updates.deployment, managed_updates=self.updates.managed,
                                      phone_provider=CloudPhoneProvider(), resolve_access=self.resolve_access,
                                      phone_registered=self._phone_registered)
        except BaseException:
            self.lock.close()
            raise
        self.vehicles = {}
        self._settings = self.db.read("vehicles", {})
        self._poll_task = None
        self._vehicle_jobs: dict[str, asyncio.Task] = {}
        self._grants_task = None
        self._latest = None
        self._wake = asyncio.Event()
        self._stopping = False
        self._closing = None
        self._maintenance = False
        self._maintenance_done = asyncio.Event()
        self._maintenance_done.set()
        self._busy = 0
        self._idle = asyncio.Event()
        self._idle.set()
        self._admin = asyncio.Lock()
        self._next_list = 0.0
        self.problem = ""

    @contextmanager
    def activity(self):
        require(not self._maintenance and not self._stopping, "unavailable")
        self._busy += 1
        self._idle.clear()
        try:
            yield
        finally:
            self._busy -= 1
            if self._busy == 0:
                self._idle.set()

    async def export(self, output):
        require(not self._maintenance and not self._stopping, "unavailable")
        self._maintenance = True
        self._maintenance_done.clear()
        try:
            # Block new mutations while completing any already submitted command.
            async with asyncio.timeout(30):
                await self._idle.wait()
                await self._drain_vehicle_jobs()
                if self.service._inflight:
                    await asyncio.gather(*(asyncio.shield(task) for task in list(self.service._inflight.values())),
                                         return_exceptions=True)
                if self._grants_task:
                    await asyncio.gather(asyncio.shield(self._grants_task), return_exceptions=True)
            await self._checkpoint()
            await finish_write(asyncio.to_thread(snapshot, self.config, output))
            self.db.write(backup_marker(self.db, now_ms(), output.stat().st_size))
        finally:
            self._maintenance = False
            self._maintenance_done.set()
            self._wake.set()

    async def _limit_grants(self, items):
        # Only a successfully read list can revoke a vehicle. Transport errors never erase data.
        # Publish it before any await so an older poll cannot reuse a grant after revocation.
        # A malformed identity is not evidence that a vehicle was unshared.
        for car in items:
            if self._settings.get(car.vin, {}).get("car_id"):
                require(car.car_id, "unavailable")
        self._latest = items
        by_vin = {car.vin: car for car in items}
        changed = False
        for vin, options in self._settings.items():
            car = by_vin.get(vin)
            valid = car and (not options["car_id"] or options["car_id"] == car.car_id) and options["source"] == car.source
            collector = self.vehicles.get(options["ref"])
            if collector and collector.publish_grants(car if valid else None):
                changed = True
            if valid:
                continue
            if not options.get("removed"):
                self.db.forget_vehicle(options["ref"])
                # A missing vehicle at startup has no collector to publish the revocation.
                if options["record"]:
                    options.update(record=False, pause_reason="vehicle_unavailable")
                options["removed"] = True
                changed = True
        if changed:
            self.db.write({"vehicles": self._settings})
        for collector in tuple(self.vehicles.values()):
            # A refresh already inside the poll lock drains its own pending pause.
            if collector._pending_pause and not collector._poll.locked():
                async with collector._poll:
                    await collector.finish_pending_pause()
        return self._latest

    async def _fetch_grants(self, rejected=None):
        items = await self.account.vehicles(rejected)
        return await self._limit_grants(items)

    async def current_grants(self, rejected=None):
        if rejected is not None:
            return await self._fetch_grants(rejected)
        if not self._grants_task or self._grants_task.done():
            self._grants_task = asyncio.create_task(self._fetch_grants())
        await asyncio.shield(self._grants_task)
        return self._latest

    async def start(self, *, polling=True):
        await asyncio.to_thread(self.archive.run, "open")
        if not self.db.read("archive_dataset"):
            info = await asyncio.to_thread(self.archive.run, "info")
            self.db.write({"archive_dataset": info["dataset_id"]})
        if self.account.client:
            try:
                await self.update_vehicles(await self.current_grants())
            except Exception as error:
                self.problem = error.code if isinstance(error, AppError) else "unavailable"
                self._next_list = time.monotonic() + 90
        if polling:
            self._poll_task = asyncio.create_task(self._poll_loop(), name="leapmore-recorder")

    async def update_vehicles(self, items):
        if items is not self._latest:
            items = await self._limit_grants(items)
        self._next_list = time.monotonic() + 3600
        available = {}
        for vehicle in items:
            options = self._settings.get(vehicle.vin)
            if options is None:
                # Default once per VIN. Never undo a manual stop, permission loss or restore.
                ref = uuid4().hex
                binding = Binding(ref, "recorder", SCOPES, _AccessVehicle(vehicle.vin))
                try:
                    record = project_vehicle(binding, vehicle)["grants"]["mileage"]
                except AppError:
                    record = False
                options = {
                    "ref": ref, "record": record, "capacity": 67.0,
                    "car_id": vehicle.car_id, "source": vehicle.source,
                }
                self.db.write({"vehicles": {**self._settings, vehicle.vin: options}})
                self._settings[vehicle.vin] = options
            if ((options["car_id"] and options["car_id"] != vehicle.car_id)
                    or options["source"] != vehicle.source):
                continue
            if options.pop("removed", None):
                self.db.write({"vehicles": self._settings})
            ref = options["ref"]
            collector = self.vehicles.get(ref)
            if not collector:
                collector = Collector(self, vehicle, ref, options)
                await collector.start()
            latest = next((car for car in self._latest if car.vin == collector.vin), None)
            if options.get("removed") or not latest:
                continue
            if collector.publish_grants(latest):
                self.db.write({"vehicles": self._settings})
                async with collector._poll:
                    await collector.finish_pending_pause()
            available[ref] = collector
        for removed_ref, collector in self.vehicles.items():
            if removed_ref not in available:
                async with collector._poll:
                    await collector.pause("vehicle_unavailable")
        self.vehicles = available
        self.problem = "" if available else "vehicle_unavailable"
        self._wake.set()

    async def _phone_registered(self, target):
        from .leap.app_journal import fingerprint
        rows = self.db.connection.execute("SELECT phone_key FROM device_phone_keys")
        return any(fingerprint([row[0]]) == target for row in rows)

    async def resolve(self, token):
        result = self.db.resolve(token, self.vehicles)
        # An existing phone is still authorized while startup waits for the network.
        if not result and not self.vehicles and self.problem in (
                "unavailable", "upstream_unavailable", "rate_limited", "waf_blocked", "upstream_auth", "forbidden", "vehicle_unavailable"):
            raise AppError(self.problem)
        return result

    async def resolve_access(self, token):
        # A successful pairing and the admin switch outlive a failed startup lookup.
        # Never expose these identities to resolve(), even while collectors are offline.
        identities = {}
        for vin, options in self._settings.items():
            if not options.get("removed"):
                ref = options["ref"]
                require(ref not in identities, "vehicle_unavailable")
                identities[ref] = _AccessVehicle(vin)
        return self.db.resolve(token, identities)

    @property
    def can_poll(self):
        return bool(not self._maintenance and not self._stopping and self.account.client
                    and not self.account.blocked and not self.account.waf_stage and not self.db.read("reauth"))

    def _schedule_vehicle(self, car, *, repair=False):
        """One scheduled operation per VIN. A slow sibling must not own the loop."""
        if self._maintenance or self._stopping or car.ref in self._vehicle_jobs:
            return

        async def run():
            if self._maintenance or self._stopping or self.vehicles.get(car.ref) is not car:
                return
            if repair:
                await car.retry_paused_write()
            else:
                await car.async_refresh(scheduled=True)

        def finished(task):
            self._vehicle_jobs.pop(car.ref, None)
            if not task.cancelled() and task.exception() is not None:
                # A collector normally sets its own retry delay. Unexpected
                # errors outside the fetch must not cause a tight wake loop.
                now = time.monotonic()
                if repair and car._retry_write_at <= now:
                    car._retry_write_at = now + 60
                elif not repair and car._next <= now:
                    car._next = now + car.interval()
            self._wake.set()

        task = asyncio.create_task(run(), name="leapmore-vehicle")
        self._vehicle_jobs[car.ref] = task
        task.add_done_callback(finished)

    async def _drain_vehicle_jobs(self):
        # A timed-out backup must not cancel an in-progress recorder transaction.
        if self._vehicle_jobs:
            await asyncio.gather(*(asyncio.shield(t) for t in self._vehicle_jobs.values()), return_exceptions=True)

    async def _poll_loop(self):
        while not self._stopping:
            self._wake.clear()
            try:
                if not self._maintenance:
                    for c in self.vehicles.values():
                        if c.interrupted and not c.options["record"] and c._retry_write_at <= time.monotonic():
                            self._schedule_vehicle(c, repair=True)
                active = (any(opt["record"] for opt in self._settings.values())
                          or any(c.app_views.active for c in self.vehicles.values()))
                if self.can_poll and (active or not self.vehicles):
                    with self.activity():
                        if self._next_list <= time.monotonic():
                            async with self._admin:
                                if self.account.client:
                                    await self.update_vehicles(await self.current_grants())
                        await self.poll_once(wait=False)
            except Exception as exc:
                self.problem = exc.code if isinstance(exc, AppError) else "unavailable"
                self._next_list = time.monotonic() + 120
            next_poll = min((c._next for c in self.vehicles.values() if c.polling and c.ref not in self._vehicle_jobs),
                            default=time.monotonic() + 60)
            if not self.vehicles and self.account.client:
                next_poll = min(next_poll, self._next_list)
            delay = 60 if self.account.blocked or self.account.waf_stage or self.db.read("reauth") else max(
                1, min(60, next_poll - time.monotonic()))
            if not self._stopping:
                with suppress(TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), delay)

    async def poll_once(self, *, wait=True):
        now = time.monotonic()
        for c in self.vehicles.values():
            if c.polling and c._next <= now:
                self._schedule_vehicle(c)
        if wait:
            await self._drain_vehicle_jobs()

    async def _checkpoint(self):
        await self.records.flush()
        for collector in self.vehicles.values():
            await collector.checkpoint()

    async def close(self):
        if self._closing is None:
            self._stopping = True
            self._wake.set()
            self._closing = asyncio.create_task(self._close(), name="leapmore-shutdown")
        await finish_write(self._closing)

    async def _close(self):
        # An accepted HTTP request may still own a VIN's poll lock and need
        # both databases, even when no scheduler job or command is running.
        await self._maintenance_done.wait()
        await self._idle.wait()
        for c in self.vehicles.values():
            c.app_views.close()
        self._wake.set()
        try:
            if self._poll_task:
                await self._poll_task
            await self._drain_vehicle_jobs()
            if self._grants_task:
                await asyncio.gather(self._grants_task, return_exceptions=True)
            if self.service._inflight:
                await asyncio.gather(*list(self.service._inflight.values()), return_exceptions=True)
            if self.archive.ready:
                await asyncio.to_thread(self.archive.run, "add_stop_events",
                                        [(c.sync_vehicle_id, c.vin) for c in self.vehicles.values() if c.options["record"]])
            await self._checkpoint()
            self.db.write({c.running_key: None for c in self.vehicles.values()})
        finally:
            try:
                await asyncio.to_thread(self.archive.run, "close")
                self.archive.shutdown()
                self.db.close()
            finally:
                self.lock.close()

    def status(self):
        checked_at = now_ms()
        vehicles = []
        for ref, collector in self.vehicles.items():
            if collector.options.get("removed"):
                continue
            try:
                projection = project_vehicle(Binding(ref, "admin", SCOPES, collector), collector.vehicle)
            except AppError:
                continue
            vehicles.append({
                "vehicle_ref": ref, "name": projection["nickname"], "model": projection["model"],
                "suffix": collector.vin[-4:], "shared": projection["shared"],
                "record": collector.options["record"], "collecting": collector.app_collecting,
                **({"pause_reason": reason} if (reason := recording_pause_reason(collector.options)) else {}),
                "capacity": collector.options["capacity"],
                "grants": projection["grants"],
                "pairing_scopes": sorted(pairing_scopes(projection)),
                "control_requires_location": projection["commandRights"] == [str(COMMANDS["navigation"])],
                "health": collector.recording_health(checked_at),
                "received_at": collector.app_received_at,
                "interval": collector.interval(), "trips": len(collector.trips.trips),
                "reported_at": collector.app_reported_at, "last_sample": collector.sampling.get("last_at"),
                "unchanged": collector.sampling.get("unchanged", 0),
                "samples": collector.sampling.get("samples", 0),
                "gap_count": collector.sampling.get("gaps", 0),
                "gap_reason": collector.sampling.get("gap_reason"),
                "possible_gap_count": collector.sampling.get("possible_gaps", 0),
                "last_possible_gap": collector.sampling.get("possible_gap"),
                "last_gap": [collector.sampling["gap_start"], collector.sampling["gap_end"]]
                             if collector.sampling.get("gap_end") else None,
                "charges": len(collector.charges.sessions), "driving": bool(collector.trips.active),
                "problem": ("archive_unavailable" if collector.interrupted else
                            "waf_blocked" if self.account.waf_stage and collector.options["record"] else
                            collector.car_state_problem or collector.record_problem),
            })
        return {**self.updates.status(), "simulated": self.config.simulation, "signed_in": bool(self.account.client),
                "scenario": self.config.scenario if self.config.simulation else None,
                "scenario_started_at": int((self.db.read("scenario_start") or 0) * 1000) or None,
                "problem": "upstream_auth" if self.db.read("reauth") else
                "waf_blocked" if self.account.waf_stage == "vehicle_list" else
                "rate_limited" if self.account.blocked else self.problem,
                "intervals": self.intervals.copy(),
                "checked_at": checked_at, "archive_ready": self.archive.ready,
                "storage": storage_health(self.db, checked_at),
                "vehicles": vehicles, "devices": self.db.devices(),
                "public_url": self.config.public_url, "protocol_version": 1}

    async def admin(self, method, params):
        if method == "status":
            fields(params)
            return self.status()
        if method in ("updates", "prepare", "cancelupdate"):
            with self.activity():
                return await self.updates.handle(method, params, self)
        if method == "revoke":
            return self.db.revoke(params)
        async with self._admin:
            if method == "intervals":
                schedule = _intervals(params)
                self.db.write({"poll_intervals": schedule})
                self.intervals = schedule
                for car in self.vehicles.values():
                    car.reschedule()
                return self.status()
            if method in EDITABLE_SCOPES:
                fields(params, ("device_id", "vehicle_ref", "enabled"))
                device_id = uuid(params["device_id"])
                ref, enabled = params["vehicle_ref"], params["enabled"]
                require(isinstance(ref, str) and ref and type(enabled) is bool)
                if enabled:
                    # Check the pairing before contacting the cloud. Withdrawal also works offline.
                    self.db.editable_grants(device_id, ref)
                    require(not self.db.read("reauth"), "upstream_auth")
                    current = await self.current_grants()
                    require(ref in self.vehicles, "vehicle_unavailable")
                    self.vehicles[ref]._current(current)
                self.db.set_device_scope(device_id, ref, method, enabled, self.vehicles)
                return self.status()
            if method == "invite":
                fields(params, ("grants",), ("purpose",))
                require("purpose" not in params or params["purpose"] in ("full", "history"))
                grants = params["grants"]
                require(isinstance(grants, dict) and 0 < len(grants) <= 32)
                require(not self.db.read("reauth"), "upstream_auth")
                current = await self.current_grants()
                for ref in grants:
                    require(ref in self.vehicles, "vehicle_unavailable")
                    self.vehicles[ref]._current(current)
                return self.db.invite(grants, self.vehicles, history_only=params.get("purpose") == "history",
                                      history_location=params.get("purpose") != "full")
            if method == "sms":
                fields(params, ("phone",))
                return await self.account.sms(params["phone"])
            if method == "login":
                fields(params, ("code",))
                await self.update_vehicles(await self.account.login(params["code"]))
                return self.status()
            if method == "refresh":
                fields(params)
                await self.update_vehicles(await self.current_grants())
                return self.status()
            if method == "logout":
                fields(params, ("confirm",))
                require(params["confirm"] is True and not self.config.simulation)
                old, self.vehicles = self.vehicles, {}
                await self.account.logout()
                # Include cars that could not be loaded during offline startup. Persist
                # all stops before a single archive failure can interrupt cleanup.
                for options in self._settings.values():
                    if options["record"]:
                        options.update(record=False, pause_reason="logout")
                self.db.write({"vehicles": self._settings})
                for collector in old.values():
                    collector.app_views.close()
                    async with collector._poll:
                        await collector.pause("logout")
                return self.status()
            if method == "record":
                await self._save_recording(params)
                return self.status()
            raise AppError("unsupported")

    async def _save_recording(self, params):
        """Patch only the submitted settings. The admin lock serializes edits."""
        fields(params, ("vehicle_ref",), ("record", "capacity"))
        require("record" in params or "capacity" in params)
        ref = params["vehicle_ref"]
        require(isinstance(ref, str) and ref in self.vehicles, "vehicle_unavailable")
        c = self.vehicles[ref]
        if "capacity" in params:
            require(type(params["capacity"]) in (float, int) and 1 <= params["capacity"] <= 300)
        if "record" in params:
            require(type(params["record"]) is bool)
            if params["record"]:
                projection = c._current(await self.current_grants())
                require(projection["grants"]["mileage"], "forbidden")
        async with c._poll:
            require(not c.options.get("removed"), "vehicle_unavailable")
            changed = "record" in params and c.options["record"] != params["record"]
            if changed:
                if params["record"]:
                    require(c._grants_at_issue().get("mileage"), "forbidden")
                    await c.finish_pending_pause()
                    require(not c._pending_pause, "archive_unavailable")
                    await c.resume()
                else:
                    try:
                        await c.pause("disabled")
                    except Exception:
                        # Stopping must work even while the archive is unavailable.
                        if not c.interrupted:
                            await c._storage_failure(time.time())
            # Grants can change even while the poll lock is held. Read the
            # latest options and validate again after the last await.
            require(not c.options.get("removed"), "vehicle_unavailable")
            if params.get("record"):
                require(c._grants_at_issue().get("mileage"), "forbidden")
            updated = c.options.copy()
            if "record" in params:
                updated["record"] = params["record"]
                if params["record"]:
                    updated.pop("pause_reason", None)
            if "capacity" in params:
                updated["capacity"] = params["capacity"]
            # Never publish an enabled switch or capacity before durable storage.
            self.db.write({"vehicles": {**self._settings, c.vin: updated}})
            c.options.clear()
            c.options.update(updated)
            if "capacity" in params:
                c.trips.set_capacity(updated["capacity"])
                c.charges.capacity = updated["capacity"]
            if changed:
                if updated["record"]:
                    c.record_problem = ""
                c._next = 0
                self._wake.set()
                if not c.interrupted:
                    try:
                        await c.event("collector_started" if updated["record"] else "collector_stopped")
                    except Exception:
                        # The setting was saved. Report a storage issue, not a failed toggle.
                        await c._storage_failure(time.time())
