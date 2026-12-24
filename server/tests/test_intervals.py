"""Sampling schedule changes using only the encrypted simulator."""
import asyncio
from dataclasses import replace
import time

import pytest

from server.leap.app_models import AppError
from server.simulation import sample_frame
from server.tests.test_recording import config, instance

DEFAULT = dict(driving=15, parked=60, charging=None, viewing=None)
CUSTOM = dict(driving=27, parked=100, charging=150, viewing=None)


def test_live_schedule_and_restart(tmp_path):
    async def run():
        cfg = replace(config(tmp_path), driving_seconds=6, parked_seconds=120)
        async with instance(cfg) as (rt, c):
            assert rt.status()["intervals"] == dict(DEFAULT, driving=6, parked=120)
            for car in rt.vehicles.values():
                await car.async_refresh()
                assert car.interval() == 120
            refs = set(rt.vehicles)
            c.app_views.update("phone", "view")
            assert c.interval() == 6
            status = await rt.admin("intervals", CUSTOM)
            assert status["intervals"] == CUSTOM
            assert c.interval() == 27
            for car in rt.vehicles.values():
                expected = 27 if car is c else 100
                assert car._next == car._completed + expected
            c.app_views.update("phone", "view", leave=True)
            assert c.interval() == 100
        async with instance(cfg) as (rt, c):
            assert set(rt.vehicles) == refs
            assert rt.intervals == CUSTOM
            assert c.interval() == 100 and c.app_view_seconds == 27
    asyncio.run(run())


def test_boost_and_charge_do_not_override_driving(tmp_path):
    async def run():
        async with instance(config(tmp_path)) as (rt, c):
            assert rt.intervals == DEFAULT
            c.app_views.update("phone", "view")
            await rt.admin("intervals", dict(CUSTOM, viewing=6))
            c.state = sample_frame(c.vin, driving=True)
            c._adapt(False)
            assert c.interval() == 27
            c.state = sample_frame(c.vin)
            c._adapt(True)
            assert c.interval() == 27
            c._short_stop_until = 0
            c._launch_hint = True
            c._boost_until = time.monotonic() + 90
            assert c.interval() == 27
            c.state = sample_frame(c.vin, charging=True)
            c._adapt(False)
            assert c.interval() == 6
            c.app_views.update("phone", "view", leave=True)
            assert c.interval() == 150
            await rt.admin("intervals", DEFAULT)
            assert c.interval() == 60 and c.app_view_seconds == 15
    asyncio.run(run())


def test_validate_before_any_write_or_reschedule(tmp_path):
    async def run():
        async with instance(config(tmp_path)) as (rt, c):
            await rt.admin("intervals", CUSTOM)
            before = c._next
            for change in (dict(driving=5), dict(driving=101), dict(viewing=0),
                           dict(charging=19), dict(parked=3601), dict(parked=19),
                           dict(driving=True), dict(viewing=15.5), dict(charging="30"),
                           dict(unknown=42), dict(driving=None)):
                with pytest.raises(AppError) as exc:
                    await rt.admin("intervals", dict(CUSTOM, **change))
                assert exc.value.code == "invalid_format"
            assert rt.db.read("poll_intervals") == rt.intervals == CUSTOM
            assert c._next == before
    asyncio.run(run())


def test_saving_does_not_end_cooldown_or_reset_failures(tmp_path):
    async def run():
        async with instance(config(tmp_path)) as (rt, c):
            c._next = time.monotonic() + 900
            due = c._next
            c._failures = 1
            await rt.admin("intervals", CUSTOM)
            assert c._next == due
            c._failures = 0
            with pytest.raises(AppError):
                rt.account.block_waf()
            await rt.admin("intervals", DEFAULT)
            c.app_views.update("phone", "view")
            assert c._next == due and rt.account.waf_stage == "signal"
    asyncio.run(run())


def test_lengthening_wait_is_not_a_sampling_gap(tmp_path):
    async def run():
        async with instance(config(tmp_path)) as (rt, c):
            await c.async_refresh()
            before = c.sampling.get("gaps", 0)
            await rt.admin("intervals", dict(DEFAULT, parked=600))
            await c.capture(sample_frame(c.vin, time.time()+600), time.time()+600, location=False)
            assert c.sampling.get("gaps", 0) == before and not c._planned_wait
    asyncio.run(run())
