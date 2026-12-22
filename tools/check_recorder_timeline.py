"""Replay a week of simulated polling through encrypted stores, without a phone or cloud.

This changes the clock for collectors in this process only. It cannot establish
whether a hosted instance sleeps, how long a network request takes or whether a
platform is appropriate for actual deployment.
"""
from __future__ import annotations

from argparse import ArgumentParser
import asyncio
from contextlib import ExitStack
import json
from pathlib import Path
import secrets
import sys
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from server import account, collector, runtime, simulation  # noqa: E402
from server.storage import Config  # noqa: E402


class Clock:
    def __init__(self, start):
        self.now = start

    def time(self):
        return self.now

    def monotonic(self):
        return self.now


async def replay(folder: Path, days: int, outage: int):
    started = int(time.time()) - days * 86400
    end = started + days * 86400
    clock = Clock(started)
    config = Config(folder / "commute", secrets.token_bytes(32), secrets.token_urlsafe(32), True, scenario="commute")

    async def open_runtime():
        rt = runtime.Runtime(config)
        rt.account.client.vehicles = [simulation.sample_vehicle()]
        await rt.start(polling=False)
        assert not rt.problem and rt.account.client.started == started
        return rt, next(iter(rt.vehicles.values()))

    with ExitStack() as stack:
        for module in (runtime, account, collector, simulation):
            stack.enter_context(patch.object(module, "time", clock))
        rt, car = await open_runtime()
        stopped = False
        threshold = started + 2400
        next_day = 1
        try:
            while clock.now < end:
                if not stopped and clock.now >= threshold:
                    stopped = True
                    await rt.close()
                    clock.now += outage
                    if outage:
                        print(json.dumps({"unobserved_seconds": outage, "resume_day": int((clock.now - started) // 86400) + 1}), flush=True)
                        next_day = int((clock.now - started) // 86400) + 1
                    rt, car = await open_runtime()
                await rt.poll_once()
                assert not car.record_problem and not car.car_state_problem and car._next > clock.now
                clock.now = car._next
                if clock.now >= started + next_day * 86400:
                    print(json.dumps({"day": next_day, "trips": len(car.trips.trips), "charges": len(car.charges.sessions),
                                      "samples": car.sampling["samples"], "gaps": car.sampling.get("gaps", 0)}), flush=True)
                    next_day += 1
            assert stopped
            assert not car.trips.active and not car.charges.active and not rt.account.client.sent
            if outage == 0:
                assert len(car.trips.trips) == days * 2 and len(car.charges.sessions) == days
                assert 2500 * days <= car.sampling["samples"] <= 2700 * days
                assert not car.sampling.get("gaps", 0)
                assert all(40 <= row.distance_km <= 43 and not row.frozen for row in car.trips.trips)
            else:
                assert car.sampling.get("gaps") == 1
                assert car.trips.trips[0].frozen and car.trips.trips[0].ended_at <= threshold
                assert not any(trip.started_at < threshold and trip.ended_at > threshold + outage
                               for trip in car.trips.trips)
            result = {"simulated_days": days, "outage_seconds": outage, "samples": car.sampling["samples"],
                      "trips": len(car.trips.trips), "charges": len(car.charges.sessions),
                      "gaps": car.sampling.get("gaps", 0), "user_requests": 0}
        finally:
            await rt.close()
    result["storage_bytes"] = sum(p.stat().st_size for p in config.directory.iterdir() if p.is_file())
    return result


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=7, choices=range(1, 15))
    parser.add_argument("--outage", type=int, default=0, help="seconds skipped at the first restart")
    args = parser.parse_args()
    if args.outage and not 360 <= args.outage <= args.days * 86400 - 3600:
        parser.error("outage must leave at least one hour of simulation time")
    with TemporaryDirectory(prefix="leapmore-timeline-") as tmp:
        print(json.dumps(asyncio.run(replay(Path(tmp), args.days, args.outage))))


if __name__ == "__main__":
    main()
