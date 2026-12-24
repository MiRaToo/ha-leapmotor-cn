"""Independent long-running recorder using LeapToHA's trip and charge engines."""
from __future__ import annotations

import asyncio
from contextlib import suppress
from copy import deepcopy
import time
from uuid import uuid4
from zoneinfo import ZoneInfo

from .leap import api
from .leap.app_models import (AppError, Binding, SCOPES, VehicleViews, now_ms,
                              project_vehicle, require, state_times)
from .leap.charge_history import ChargeHistoryIndex
from .leap.charging import ChargeRecorder
from .leap.const import DEFAULT_SHORT_STOP_SECONDS, LAUNCH_BOOST_MAX_SECONDS
from .leap.energy_daily import (DailyEnergyV1Store, compose_days_v1, day_windows_v1,
                                parse_getec_day_v1, trip_rows_by_windows_v1)
from .leap.trips import TripRecorder
from .simulation import demo_drive
from .storage import Records, finish_write

ZONE = ZoneInfo("Asia/Shanghai")


def _without_location(state):
    st = deepcopy(state)
    for table in (st.signals, st.native_raw, st.raw):
        for key in list(table):
            if str(key) in ("2", "3", "3724", "3725", "2191", "2190") or str(key).startswith(
                    ("latitude", "longitude")):
                table.pop(key)
    st.coordinate_system = "unknown"
    return st


class _StandaloneTrips(TripRecorder):
    """A refreshed state after a disk error cannot finish an earlier drive."""

    def __init__(self, collector, store):
        super().__init__(None, collector.vin, collector.options["capacity"], collector.interval, store("trips"),
                         shard_store_factory=lambda month: store(f"track:{month}"))
        self._collector = collector

    def can_finish_current(self, st):
        return not self._collector.interrupted and super().can_finish_current(st)


class _StateReadError(AppError):
    """Keep the phone protocol unchanged. Only the admin sees this coarse category."""

    def __init__(self, reason):
        super().__init__("unavailable")
        self.reason = reason


class Collector:
    """One VIN. Vehicle state and statistics stay available with recording disabled."""

    def __init__(self, runtime, vehicle, ref, options):
        self.runtime, self.vehicle, self.ref = runtime, vehicle, ref
        self.app_auth_source = runtime.account
        self._health_key = "sampling:" + ref
        self.running_key = "running:" + ref
        self.sampling = runtime.db.read(self._health_key, {})
        self._saved_sampling = self.sampling.copy()
        self._needs_reload = False
        self._outbox = "archive_links:" + ref
        self.vin = vehicle.vin
        self.sync_archive = runtime.archive
        self.sync_vehicle_id = ""
        self._poll = asyncio.Lock()
        self.app_frame_in_flight = False
        self._last_failure_at = 0.0
        self._read_error = ""
        self._read_stage = ""
        self._failed_at = None
        self._sample_result = ""
        self._energy_lock = asyncio.Lock()
        self._week = {}
        self.state = None
        self.reev = options.get("powertrain") == "reev"
        self.app_received_at = None
        self.app_reported_at = None
        self.car_state_problem = ""
        self.record_problem = ""
        self.last_update_success = False
        self.options = options
        self._next = 0.0
        self._planned_wait = 0
        self.app_views = VehicleViews(self.reschedule)
        self._failures = 0
        self._retry_write_at = 0.0
        # A different VIN or a concurrent daily-statistics query must not commit
        # this vehicle's pending samples before the poll has finished.
        self._record = Records(runtime.db, exclusive=True)
        self._location = False
        self._grant_revision = 0
        self._pending_pause = ""
        self._launch_hint = False
        self._boost_until = 0.0
        self._short_stop_until = 0.0
        self._init_recorders()
        self.daily = DailyEnergyV1Store(None, self.vin, runtime.records.store(f"ledger:{ref}:daily"),
                                        time_zone=str(ZONE))

    def energy_pref(self):
        return self.options.get("powertrain", "auto")

    def set_powertrain(self, preference):
        require(preference in ("auto", "bev", "reev"))
        require(not self.options.get("removed") and self.runtime._settings.get(self.vin) is self.options,
                "vehicle_unavailable")
        updated = {**self.options, "powertrain": preference}
        self.runtime.db.write({"vehicles": {**self.runtime._settings, self.vin: updated}})
        self.options.update(updated)
        self.reev = preference == "reev" or (
            preference == "auto" and api.is_reev(self.state.signals if self.state else {}))

    def _init_recorders(self):
        store = lambda suffix: self._record.store(f"ledger:{self.ref}:{suffix}")
        capacity = self.options["capacity"]
        self.trips = _StandaloneTrips(self, store)
        self.charges = ChargeRecorder(None, self.vin, capacity, store=store("charges"),
                                      timezone=ZONE, account_scope=self.ref)
        self.charge_history_index = ChargeHistoryIndex(None, self.vin, store("charge-index"))

    @property
    def app_refresh_due(self):
        # Reading a vehicle without automatic recording must still return current data.
        # A failed read observes the normal retry delay instead of hammering the provider.
        if self.car_state_problem:
            return time.monotonic() >= self._next
        return (not self.state or not self.app_received_at or time.monotonic() >= self._next
                or now_ms() - self.app_received_at >= self.interval() * 1000)

    @property
    def app_collecting(self):
        return bool(self.options["record"] and self.state and self.last_update_success
                    and not self.sampling.get("paused") and not self.record_problem
                    and not self.session_problem and not self._pending_pause)

    def recording_health(self, now):
        """Read-only admin snapshot. Never refresh credentials or request a car frame."""
        enabled = self.options["record"]
        retry = None
        account = self.runtime.account
        blocked = account.blocked or bool(account.waf_stage)
        if enabled and not self.app_frame_in_flight and (blocked or self.car_state_problem and self.runtime.can_poll):
            # Both the account cooldown and the per-car backoff must expire.
            due = now + int((self._next - time.monotonic()) * 1000)
            if blocked:
                due = max(due, int(max(self._rate_limited_until, account.signal_waf_until) * 1000))
            if due > now:
                retry = due
        # A newly enabled recorder may still have an old frame from an earlier manual read.
        receipt = self.app_received_at or 0
        if self.sampling.get("pause_reason") == "waiting":
            receipt = max(receipt, self.sampling.get("watermark") or 0)
        delayed = bool(enabled and receipt and now - receipt > self._gap_limit_ms(self.interval()))
        return {
            "stage": account.waf_stage or self._read_stage,
            "read_error": self._read_error, "failed_at": self._failed_at,
            "retry_at": retry, "reading": self.app_frame_in_flight,
            "delayed": delayed, "sample": self._sample_result,
            "moving_or_charging": bool(self.trips.active or self.charges.active or
                                       self._driving() or (self.state and self.state.charging)),
        }

    def publish_grants(self, vehicle):
        """Publish changes synchronously, including while an older state request is in flight."""
        previous = self._grants_at_issue()
        if vehicle is not None:
            self.vehicle = vehicle
        current = self._grants_at_issue() if vehicle is not None else {}
        if not current or previous != current:
            self._grant_revision += 1
        if not current.get("location"):
            if self._location and self.state:
                self.state = _without_location(self.state)
            self._location = False
        if not current:
            self.app_views.close()
            self.state = self.app_received_at = self.app_reported_at = None
            self.last_update_success = False
        if not current.get("mileage") and self.options["record"]:
            self._pending_pause = "forbidden" if vehicle is not None else "vehicle_unavailable"
            self.record_problem = self._pending_pause
            self.options.update(record=False, pause_reason=self._pending_pause)
            return True
        return False

    def _grants_at_issue(self):
        try:
            return self._current([self.vehicle])["grants"]
        except AppError:
            return {}

    async def finish_pending_pause(self):
        if self._pending_pause:
            try:
                await self.pause(self._pending_pause)
            except Exception:
                if not self.interrupted:
                    await self._storage_failure(time.time())
            else:
                if self.record_problem == self._pending_pause:
                    self.record_problem = ""
                self._pending_pause = ""

    @property
    def client(self):
        return self.runtime.account.for_vehicle(self.vehicle)

    @property
    def session_problem(self):
        return self.runtime.account.problem

    @property
    def _rate_limited_until(self):
        return self.runtime.account._blocked_until

    @property
    def _waf_blocked_until(self):
        return self.runtime.account.signal_waf_until

    def _enter_rate_limit(self, _reason):
        self.runtime.account.rate_limited()

    async def async_app_vehicles(self):
        return await self.runtime.current_grants()

    async def archive(self, name, *args):
        return await asyncio.to_thread(self.sync_archive.run, name, *args)

    async def _load_recorders(self):
        if self._needs_reload:
            self._record.pending.clear()
            self._init_recorders()
        # Replay the committed phase before loading a charge recorder, which
        # seals any active session on restart. Never invent a replacement sample.
        pending = await self._record.store(self._outbox).async_load()
        if pending:
            await self._publish_links(pending)
            await self._record.store(self._outbox).async_remove()
        interrupted_charge = (await self.charges._store.async_load() or {}).get("active")
        for recorder in (self.trips, self.charges, self.charge_history_index):
            await recorder.async_load()
        self.charges.attach_history(self.charge_history_index, official_available=True)
        links = []
        if interrupted_charge and self.charges.sessions:
            # ChargeRecorder seals unfinished sessions on restart. Update the archive phase too.
            session = self.charges.sessions[-1]
            if session.get("id") == interrupted_charge.get("id") and session.get("ended_at"):
                if self.interrupted and self.interrupted["reason"] == "storage_error":
                    session["reason"] = "写入中断"
                links.append(("charge", session["id"], None, "partial", int(session["started_at"] * 1000),
                              int(session["ended_at"] * 1000)))
        if links or self.trips.discarded_trip_ids:
            await self._commit_links(links)
        self._needs_reload = False

    async def start(self):
        self.sync_vehicle_id = await self.archive("ensure_vehicle", self.vin, self.vehicle.nick_name)
        await self._load_recorders()
        await self.daily.async_load()
        await self.archive("set_migration_status", self.sync_vehicle_id, "complete", self.vin)
        now = time.time()
        uncertain = False
        if self.options["record"]:
            running = self.runtime.db.read(self.running_key)
            # A volume that became completely unwritable may hold no failure
            # marker. Only a clean shutdown clears this independent start flag.
            self.runtime.db.write({self.running_key: True})
            if running and self.sampling.get("last_at") and not self.sampling.get("paused") and not self.interrupted:
                # A measurable gap still counts even if shutdown was abrupt.
                await self.check_gap(now)
                if not self.sampling.get("paused"):
                    uncertain = True
                    await self._remember_interruption(now, "unclean_shutdown")
        await self.recover_interruption(now)
        if self.options["record"]:
            if not uncertain:
                await self.event("collector_started")
            await self.check_gap(now)
        elif self.trips.active or self.sampling.get("last_at") and not self.sampling.get("paused"):
            await self.pause("disabled")
        if (self.runtime.config.simulation and self.runtime.config.scenario == "demo"
                and not self.runtime.db.read("seeded:" + self.ref)):
            for frame in demo_drive(self.vin, time.time()):
                await self.capture(frame, frame.collect_time / 1000, location=True)
            self.runtime.db.write({"seeded:" + self.ref: True})
        await self.flush_records()
        await self.runtime.records.flush()

    async def event(self, kind, **extra):
        await self.archive("add_capture_event", self.sync_vehicle_id,
                           {"event": kind, "occurred_at_ms": now_ms(), "origin": "leapmotor_cloud", **extra},
                           self.vin or "")

    def _driving(self):
        return bool(self.state and (self.state.vehicle_state == "driving" or (self.state.get("speed") or 0) > 0))

    def _adapt(self, was_driving):
        now, st = time.monotonic(), self.state
        driving = self._driving()
        gear = st.get("gear") if st else None
        hint = bool(st and not driving and not st.charging and (st.locked is False or st.flag("ready") or gear not in (None, 0, 2)))
        if hint and not self._launch_hint:
            self._boost_until = now + LAUNCH_BOOST_MAX_SECONDS
        self._launch_hint = hint
        if was_driving and not driving:
            self._short_stop_until = now + DEFAULT_SHORT_STOP_SECONDS

    def reschedule(self):
        # A view may speed up reads, but never enable storage or reset a retry delay.
        if not self._failures and not self.runtime.account.blocked and not self.runtime.account.waf_stage:
            self._planned_wait = self.interval() if hasattr(self, "_completed") else 0
            self._next = getattr(self, "_completed", 0) + self._planned_wait
        self.runtime._wake.set()

    @property
    def polling(self):
        return not self.options.get("removed") and (self.options["record"] or self.app_views.active)

    @property
    def app_view_seconds(self):
        return self._interval(viewing=True)

    def interval(self):
        return self._interval(viewing=self.app_views.active)

    def _interval(self, *, viewing):
        cfg, now = self.runtime.intervals, time.monotonic()
        charging = bool(self.state and self.state.charging)
        parked = cfg["charging"] if charging and cfg["charging"] is not None else cfg["parked"]
        return api.choose_poll_seconds(
            parked=parked, trip=cfg["driving"], driving=self._driving(),
            launch_boost=not charging and self._launch_hint and now < self._boost_until,
            short_stop=not charging and now < self._short_stop_until,
            rate_limited=self.runtime.account.blocked,
            viewing_seconds=(cfg["viewing"] or cfg["driving"]) if viewing else None,
        )

    async def flush_records(self, *, accepted_sample=False):
        saving_health = self._health_key in self._record.pending
        await self._record.flush(accepted_sample=accepted_sample)
        if saving_health:
            self._saved_sampling = self.sampling.copy()

    async def checkpoint(self):
        """Do not mix an interrupted poll's callbacks into a clean shutdown or backup."""
        if self.interrupted:
            await self.runtime.db.record_io(self.runtime.db.write, {self._health_key: self.sampling})
        else:
            await self.flush_records()

    def _last_completed(self):
        return {"trip": self.trips.trips[-1].id if self.trips.trips else None,
                "charge": self.charges.sessions[-1]["id"] if self.charges.sessions else None}

    def _links(self, before, observation=None):
        """Freeze concrete transitions now, including multiple completions in one poll."""
        links = []
        for kind, previous in before.items():
            trip = kind == "trip"
            active = self.trips.active if trip else self.charges.active
            completed = self.trips.trips if trip else self.charges.sessions
            rows = [(active, True)] if active else []
            for item in reversed(completed):
                if (item.id if trip else item["id"]) == previous:
                    break
                rows.append((item, False))
            for item, recording in rows:
                row = item.summary() if trip else item
                partial = row.get("partial") or row.get("frozen") or row.get("approx_time")
                phase = "recording" if recording else "partial" if partial else "completed"
                links.append((kind, row["id"], observation, phase, int(row["started_at"] * 1000),
                              int(row["ended_at"] * 1000) if row.get("ended_at") else None))
        return links

    async def _publish_links(self, intent):
        """Replays are safe: each (record, observation) and phase is idempotent."""
        require(intent["version"] == 1 and intent["vehicle_id"] == self.sync_vehicle_id, "archive_unavailable")
        if intent["discarded"]:
            await self.archive("discard_trip_groups", self.sync_vehicle_id, intent["discarded"], self.vin)
        for link in intent["links"]:
            await self.archive("associate_observation", self.sync_vehicle_id, *link, self.vin)

    async def _commit_links(self, links, *, accepted_sample=False):
        # Under this VIN's poll lock, at most one delivery can be outstanding.
        # The outbox and the ledger it describes share one SQLCipher transaction.
        discarded = sorted(self.trips.discarded_trip_ids)
        if not links and not discarded:
            await self.flush_records(accepted_sample=accepted_sample)
            return
        intent = {"version": 1, "vehicle_id": self.sync_vehicle_id, "links": links, "discarded": discarded}
        store = self._record.store(self._outbox)
        store.async_delay_save(lambda: intent)
        await self.flush_records(accepted_sample=accepted_sample)
        await self._publish_links(intent)
        if discarded:
            self.trips.discarded_trip_ids.difference_update(discarded)
            self.trips._save_soon()
        await store.async_remove()

    async def async_commit_trip_end(self, tid, now, previous):
        # app_service holds _poll from the final authorization check to commit.
        # Manual completion changes a boundary, never the last sample's owner.
        require(tid == previous[0], "conflict")
        try:
            await finish_write(self._commit_links(self._links({"trip": previous[1]})))
        except Exception:
            await self._storage_failure(now)
            raise

    def _save_health(self):
        self._record.store(self._health_key).async_delay_save(lambda: self.sampling)

    @property
    def interrupted(self):
        return self.sampling.get("interruption")

    async def _remember_interruption(self, now, reason="storage_error"):
        """Remember the first failed receipt even if both encrypted databases are full."""
        at = int(now * 1000)
        marker = self.interrupted
        if not marker:
            # Ingest can fail again immediately after the previous gap transaction.
            # Count the whole period until the next valid sample only once.
            continuing = self.sampling.get("paused") and self.sampling.get("pause_reason") == reason
            previous = self.sampling.get("gap_id") if continuing else None
            marker = {"id": previous or str(uuid4()), "reason": reason, "at": at}
        self.sampling["interruption"] = {**marker, "through": max(at, marker.get("through", 0))}
        self._saved_sampling = self.sampling.copy()
        with suppress(Exception):
            await self.runtime.db.record_io(self.runtime.db.write, {self._health_key: self.sampling})

    async def _storage_failure(self, now):
        self.record_problem = "archive_unavailable"
        self._retry_write_at = time.monotonic() + 60
        self._record.pending.clear()
        self.sampling = self._saved_sampling.copy()
        # A failed ledger transaction may have advanced the mutable odometer,
        # or the ledger committed an outbox that the archive has not applied.
        # Mark both cases before even the interruption write can be cancelled.
        self._needs_reload = True
        await self._remember_interruption(now)
        with suppress(Exception):
            await finish_write(self._load_recorders())

    def _seal(self, now):
        previous = self._last_completed()
        self.trips.pause_capture(now)
        self.charges.pause_capture()
        return self._links(previous)

    async def recover_interruption(self, now):
        marker = self.interrupted
        if marker:
            # Keep the poll lock until replay, sealing and the new boundary
            # commit have all settled, even if a caller leaves mid-recovery.
            await finish_write(self._recover_interruption(now, marker))

    async def _recover_interruption(self, now, marker):
        try:
            if self._needs_reload:
                await self._load_recorders()
            if associations := marker.get("associations"):
                # v0.4.0 persisted the previous IDs on a handled disk error.
                before = {key: associations[key] for key in ("trip", "charge")}
                await self._commit_links(self._links(before, associations["observation"]))
            last = self.sampling.get("last_at") or marker["at"]
            end = max(last, marker["through"], int(now * 1000))
            reason = marker["reason"]
            await self.archive("record_interruption", self.sync_vehicle_id, marker["id"], marker["at"], reason,
                               self.vin or "")
            links = self._seal(last / 1000)
            if reason == "unclean_shutdown":
                self.sampling.update(possible_gaps=self.sampling.get("possible_gaps", 0) + 1,
                                     possible_gap=[last, end])
                watermark = last
            else:
                if marker["id"] != self.sampling.get("gap_id"):
                    self.sampling.update(gaps=self.sampling.get("gaps", 0) + 1, gap_id=marker["id"],
                                         gap_start=last, gap_reason=reason)
                self.sampling["gap_end"] = end
                watermark = marker["through"]
            self.sampling.update(paused=True, pause_reason=reason,
                                 watermark=max(watermark, self.sampling.get("watermark") or 0))
            del self.sampling["interruption"]
            self._save_health()
            await self._commit_links(links)
            self.record_problem = self._pending_pause
        except Exception:
            await self._storage_failure(now)
            raise

    async def retry_paused_write(self):
        """Recover a disabled vehicle's local ledger without any new cloud read."""
        async with self._poll:
            if self.options["record"] or not self.interrupted:
                return
            await self.recover_interruption(time.time())
            await self.finish_pending_pause()

    async def pause(self, reason, *, at=None):
        now = time.time() if at is None else at
        await self.recover_interruption(now)
        if self.sampling.get("paused") and not self.trips.active and not self.charges.active:
            return
        links = self._seal(now)
        self.sampling.update(paused=True, pause_reason=reason, watermark=int(now * 1000))
        self._save_health()
        try:
            await finish_write(self._commit_links(links))
        except Exception:
            await self._storage_failure(now)
            raise

    async def resume(self):
        await self.recover_interruption(time.time())
        self.runtime.db.write({self.running_key: True})
        self._sample_result = ""
        self.sampling.update(paused=True, pause_reason="waiting", watermark=now_ms())
        self._save_health()
        await self.flush_records()

    @staticmethod
    def _gap_limit_ms(interval):
        return max(300, 3 * interval) * 1000

    async def check_gap(self, now):
        last = self.sampling.get("last_at")
        # Identical parked frames can be normal. When moving or charging, a stream
        # of stale frames cannot extend a trip or charge beyond its last evidence.
        if not self.trips.active and not self.charges.active:
            last = self.sampling.get("last_poll_at", last)
        if not last or self.sampling.get("paused"):
            return
        gap = int(now * 1000) - last
        # A longer wait requested during this poll cycle is not an outage.
        # Never apply a new setting retroactively when starting after downtime.
        interval = max(self.sampling.get("interval", self.interval()), self._planned_wait)
        if gap > self._gap_limit_ms(interval):
            self.sampling.update(gaps=self.sampling.get("gaps", 0) + 1,
                                 gap_start=last, gap_end=int(now * 1000), gap_reason="sample_gap")
            # Do not attribute unobserved mileage, energy or positions to either side of the gap.
            await self.pause("gap", at=last / 1000)
            await self.event("poll_failed", status="failed", business_code="sample_gap")

    async def capture(self, state, now, *, location):
        await self.recover_interruption(now)
        try:
            self._sample_result = await finish_write(self._capture(state, now, location=location))
            self.record_problem = self._pending_pause
        except Exception:
            await self._storage_failure(now)
            raise

    async def _capture(self, state, now, *, location):
        await self.check_gap(now)
        self._planned_wait = 0
        if self._pending_pause or self.options.get("removed"):
            return
        location = location and self._grants_at_issue().get("location", False)
        received = int(now * 1000)
        reported, collected, _ = state_times(state, received)
        stamp = reported or collected
        watermark = self.sampling.get("watermark")
        if watermark and stamp <= watermark:
            return "before_resume" if stamp else "missing_time"
        st = state if location else _without_location(state)
        observation = await self.archive(
            "ingest", self.sync_vehicle_id, st.raw_layout, {**st.native_raw, **(
                {"1182": st.raw["1182"]} if "1182" in st.raw else {})},
            st.source_timestamps, received, st.coordinate_system, self.interval(), self.vin)
        self.sampling.update(last_poll_at=received)
        if not stamp or stamp <= self.sampling.get("vehicle_at", 0) or received - stamp > 30 * 60_000:
            # Preserve the raw observation (including same-time corrections) for
            # inspection, but never turn an old response into new motion or energy.
            self.sampling.update(unchanged=self.sampling.get("unchanged", 0) + 1)
            self._save_health()
            await self.flush_records()
            if not stamp:
                return "missing_time"
            if stamp == self.sampling.get("vehicle_at"):
                return "repeated"
            return "older" if stamp < self.sampling.get("vehicle_at", 0) else "expired"
        before = self._last_completed()
        self.trips.process(st, now=now, reev=self.reev,
                           c10=api.is_c10(self.vehicle.car_type, self.vehicle.series_name))
        self.charges.process(st, now=now)
        self.sampling.update(last_at=received, vehicle_at=stamp, interval=self.interval(),
                             samples=self.sampling.get("samples", 0) + 1,
                             paused=False, pause_reason="", watermark=None)
        self._save_health()
        await self._commit_links(self._links(before, observation), accepted_sample=True)
        return "accepted"

    def _current(self, vehicles):
        match = next((v for v in vehicles if v.vin == self.vin), None)
        require(not self.options.get("removed") and match and match.source == self.vehicle.source
                and (not self.vehicle.car_id or self.vehicle.car_id == match.car_id), "vehicle_unavailable")
        return project_vehicle(Binding(self.ref, "recorder", SCOPES, self), match)

    async def _fetch(self, verified=None):
        self._read_stage = "vehicle_list"
        # Reuse only the list obtained in this very phone request. Never
        # transfer it across a poll queue, cooldown or a new grant lookup.
        task = self.runtime._grants_task
        if (verified is not None and verified is self.runtime._latest and task and task.done()
                and not task.cancelled() and task.exception() is None and not self.runtime.account.blocked
                and not self.runtime.db.read("reauth")):
            items = verified
        else:
            items = await self.async_app_vehicles()
        vehicle = self._current(items)
        for attempt in range(2):
            revision = self._grant_revision
            client = self.client
            self._read_stage = "signal"
            require(not self.runtime.account.waf_stage, "waf_blocked")
            st = await asyncio.to_thread(client.get_car_state, self.vin)
            if getattr(st, "waf_blocked", False):
                self.runtime.account.block_waf()
            response = {"code": st.resp_code}
            if api.is_rate_limited(response):
                self.runtime.account.rate_limited()
            if api.is_auth_error(response) or api.is_signature_error(response):
                if attempt:
                    self.runtime.account.problem = "upstream_auth"
                    self.runtime.db.write({"reauth": True})
                    raise AppError("upstream_auth")
                self._read_stage = "vehicle_list"
                items = await self.runtime.current_grants(rejected=client.session.car_token)
                vehicle = self._current(items)
                continue
            if not st.raw and self.vehicle.car_type == "T03":
                st = await asyncio.to_thread(client.try_t03_car_state, self.vin, st.resp_code) or st
                if getattr(st, "waf_blocked", False):
                    self.runtime.account.block_waf()
            response = {"code": st.resp_code}
            if api.is_rate_limited(response):
                self.runtime.account.rate_limited()
            if api.is_auth_error(response) or api.is_signature_error(response):
                raise AppError("upstream_auth")
            if st.resp_code not in (0, 200, None):
                raise _StateReadError("network" if st.resp_code == -1 else "rejected")
            if not st.raw:
                raise _StateReadError("empty")
            for vin in (st.vin, st.source_vin, st.raw.get("vin")):
                require(not vin or str(vin).strip().upper() == self.vin, "vehicle_unavailable")
            require(self.runtime.vehicles.get(self.ref) is self, "vehicle_unavailable")
            # A concurrent list read may have reduced access during the transport call.
            # Do not reuse an earlier grant, even when the owner has already restored it.
            latest = self._current([self.vehicle])
            require(revision == self._grant_revision, "forbidden")
            return st, {k: v and latest["grants"][k] for k, v in vehicle["grants"].items()}
        raise AppError("upstream_auth")

    async def refresh_with_grants(self, items):
        if self._poll.locked():
            await self.async_refresh()
        else:
            await self.async_refresh(verified=items)

    async def async_refresh(self, *, scheduled=False, verified=None):
        requested = time.monotonic()
        if self._poll.locked() or self._pending_pause:
            verified = None
        async with self._poll:
            await self.finish_pending_pause()
            # A view may have ended, access may have changed, or a manual read
            # may have published a newer frame while this timer waited for I/O.
            if scheduled and (not self.polling or self._next > time.monotonic() or not self.runtime.can_poll
                              or self.runtime.vehicles.get(self.ref) is not self):
                return
            if self.app_received_at and getattr(self, "_completed", 0) > requested:
                return
            if self._last_failure_at > requested and self.car_state_problem:
                raise AppError(self.car_state_problem)
            require(not self.runtime.account.waf_stage, "waf_blocked")
            self.app_frame_in_flight = True
            try:
                state, grants = await self._fetch(verified)
            except Exception as exc:
                await self.finish_pending_pause()
                self.last_update_success = False
                self.car_state_problem = exc.code if isinstance(exc, AppError) else "unavailable"
                self._failed_at = now_ms()
                self._read_error = (exc.reason if isinstance(exc, _StateReadError) else
                                    "timeout" if isinstance(exc, TimeoutError) else
                                    "network" if isinstance(exc, ConnectionError) else "")
                self._failures = min(self._failures + 1, 6)
                delay = 15 * 60 if self.car_state_problem == "waf_blocked" else max(self.interval(), 15 * 2**self._failures)
                self._next = time.monotonic() + delay
                if self.options["record"]:
                    if self.car_state_problem in ("forbidden", "vehicle_unavailable", "upstream_auth"):
                        await self.pause(self.car_state_problem)
                    await self.event("poll_failed", status="failed", business_code=self.car_state_problem)
                self._last_failure_at = time.monotonic()
                raise AppError(self.car_state_problem) from None
            finally:
                self.app_frame_in_flight = False
            now = time.time()
            self._location = grants["location"]
            was_driving = self._driving()
            self.state = state if self._location else _without_location(state)
            self._adapt(was_driving)
            preference = self.energy_pref()
            self.reev = preference == "reev" or (preference == "auto" and api.is_reev(state.signals))
            self.app_received_at = int(now * 1000)
            self.app_reported_at = state_times(self.state, self.app_received_at)[0]
            self.last_update_success = True
            self._completed = time.monotonic()
            self.car_state_problem = ""
            self._failed_at = None
            self._read_stage = self._read_error = self._sample_result = ""
            self._failures = 0
            # Freshness starts at publication, not after archive and ledger I/O.
            self._next = self._completed + self.interval()
            if self.options["record"] and grants["mileage"]:
                try:
                    await self.capture(self.state, now, location=self._location)
                except Exception:
                    if not self.interrupted:
                        await self._storage_failure(now)
            else:
                self.record_problem = ("archive_unavailable" if self.interrupted else
                                       "" if not self.options["record"] else "forbidden")
                if self.record_problem == "forbidden":
                    await self.pause("forbidden")
            await self.finish_pending_pause()

    async def ensure_lastweek_ec(self, *, force=False):
        begin, end = api.previous_week_window_seconds()
        if not force and self._week.get("begin") == begin and time.time() - self._week["fetched_at"] < 3600:
            return self._week
        response = await asyncio.to_thread(self.client.get_lastweek_ec, self.vin, begin, end)
        parsed = api.parse_lastweek_ec(response.get("data", {}))
        if parsed:
            self._week = dict(parsed, begin=begin, end=end, fetched_at=time.time())
            return self._week
        return None

    async def ensure_energy_days(self, days):
        async with self._energy_lock:
            now = time.time()
            windows = day_windows_v1(days, ZONE, now)
            today = windows[-1][0]
            for day, start, end in self.daily.plan(windows, str(ZONE), now, budget=3):
                response = await asyncio.to_thread(self.client.get_lastweek_ec, self.vin, start, end)
                if api.is_rate_limited(response):
                    self.runtime.account.rate_limited()
                parsed = parse_getec_day_v1(response)
                if isinstance(parsed, dict):
                    self.daily.record(day, parsed, str(ZONE), start, end, now)
                else:
                    self.daily.miss(day, now)
            await self.runtime.records.flush()
            cache = {day: self.daily.get(day, str(ZONE), a, b, today=day == today, now=now)
                     for day, a, b in windows}
            trips = trip_rows_by_windows_v1(self.trips.trips, windows, ZONE)
            rows = compose_days_v1(windows, cache, {}, {}, trips, now=now, today=today)
            pending = len(self.daily.plan(windows, str(ZONE), now, budget=31))
            return {"days": rows, "pending": pending, "time_zone": str(ZONE)}
