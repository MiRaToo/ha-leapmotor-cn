"""Exercise the real scheduled recorder, encrypted storage and mobile HTTP API.

This local-only test advances the simulator and scheduler clocks. No commands,
provider sessions, stored keys, external URLs or automatic space wake-ups.
"""
from __future__ import annotations

import asyncio
from contextlib import ExitStack
from pathlib import Path
import secrets
import sys
import tempfile
import time
from unittest.mock import patch
from uuid import uuid4

from aiohttp.test_utils import TestClient, TestServer

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server import account, collector, runtime, simulation
from server.http import create_app, _RUNTIME
from server.storage import Config


class Clock:
    start = int(time.time()) - 48_000
    elapsed = 0

    def time(self):
        return self.start + self.elapsed

    def monotonic(self):
        return 100_000 + self.elapsed


async def post(client, path, token=None, *, status=200, **data):
    headers = {"X-LeapMore-Authorization": "Bearer " + token} if token else {}
    async with client.post(path, json=data, headers=headers, allow_redirects=False) as reply:
        assert reply.status == status, (path, reply.status)
        return (await reply.json())["result" if status == 200 else "error"]


async def pair(client, config, ref, purpose):
    scopes = ["state", "mileage"]
    if purpose == "full":
        scopes.extend(["location", "control"])
    invite = await post(client, "/admin/v1/invite", config.admin, grants={ref: scopes}, purpose=purpose)
    device = await post(client, "/api/v1/pair", code=invite["code"], device_id=str(uuid4()),
                        label="offline simulation", **({"purpose": purpose} if purpose == "history" else {}))
    assert device["auth_header"] == "X-LeapMore-Authorization"
    return device["token"]


async def read(client, ref, token, purpose, *, complete, cursor=None):
    car, = await post(client, "/api/v1/vehicles", token)
    assert car["id"] == ref and car["vin"].startswith("TEST")
    assert car["backendAccess"]["historyOnly"] == (purpose == "history")
    route = dict(vehicle_ref=ref, vin=car["vin"])
    trips = (await post(client, "/api/v1/history/trips/list", token, **route, days=7))["trips"]
    sessions = (await post(client, "/api/v1/history/charging/history", token, **route, days=7))["sessions"]
    if not complete:
        assert not trips and not sessions
        return
    assert len(trips) == 2 and len(sessions) == 1, (len(trips), len(sessions))
    session = sessions[0]
    assert not session["active"] and not session.get("partial") and 6.1 < session["kwh"] < 6.6, session["kwh"]
    assert all(40.5 <= trip["distance_km"] <= 42.1 for trip in trips)
    assert len({trip["id"] for trip in trips}) == 2
    sizes = []
    for trip in trips:
        track = await post(client, "/api/v1/history/trips/track", token, **route,
                           trip_id=trip["id"], status=200 if purpose == "full" else 403)
        if purpose == "history":
            assert track["code"] == "forbidden"
        else:
            assert len(track["points"]) > 100
            sizes.append(len(track["points"]))
    vehicles = await post(client, "/api/v1/history/v1/vehicles", token, vehicle_ref=ref)
    entry, = vehicles["vehicles"]
    assert entry["vin"] == car["vin"]
    area = dict(vehicle_ref=ref, vehicle_id=entry["vehicle_id"])
    if cursor is None:
        following, seen, observations, records = {}, set(), set(), set()
        while True:
            page = await post(client, "/api/v1/history/v1/bootstrap", token, **area, **following, limit=200)
            assert page["items"]
            for item in page["items"]:
                if item["entity_type"] == "observation":
                    row = item["data"]
                    assert row["observation_id"] not in observations
                    observations.add(row["observation_id"])
                    if purpose == "history":
                        assert not {"latitude", "longitude"}.intersection(row)
                elif item["entity_type"] == "record":
                    records.add(item["data"]["record_id"])
            if not page["has_more"]:
                cursor = page["cursor"]
                break
            next_token = page["next_page_token"]
            assert next_token and next_token not in seen and len(seen) < 100
            seen.add(next_token)
            following = {"page_token": next_token}
        assert len(observations) >= 1600 and seen and cursor
        assert records == {trip["id"] for trip in trips} | {session["id"]}
    else:
        page = await post(client, "/api/v1/history/v1/pull", token, **area, cursor=cursor)
        assert not page["has_more"] and page["changes"] and page["next_cursor"] != cursor
        once = await post(client, "/api/v1/history/v1/pull", token, **area, cursor=page["next_cursor"])
        assert not once["changes"] and not once["has_more"]
    return (sorted((trip["id"], trip["distance_km"]) for trip in trips), session["id"], session["kwh"], sizes, cursor)


async def test(directory, clock):
    config = Config(directory / "commute", secrets.token_bytes(32), secrets.token_urlsafe(32),
                    simulation=True, scenario="commute")
    devices, saved = {}, {}
    async with TestClient(TestServer(create_app(config, polling=False))) as client:
        rt = client.app[_RUNTIME]
        assert len(rt.vehicles) == 2
        for ref in rt.vehicles:
            for purpose in ("full", "history"):
                token = devices[ref, purpose] = await pair(client, config, ref, purpose)
                await read(client, ref, token, purpose, complete=False)
        print("PASS empty archives for two simulated C10s, full and history-only phones", flush=True)
        # Exactly the scheduler's real due times, without waiting for wall clock
        # time to pass. No API requests are made between the initial and final reads.
        while clock.elapsed <= 47_940:
            if rt._next_list <= clock.monotonic():
                await rt.update_vehicles(await rt.current_grants())
            await rt.poll_once()
            assert all(not c.record_problem and not c.app_views.active for c in rt.vehicles.values())
            due = min(c._next for c in rt.vehicles.values())
            assert 0 < due - clock.monotonic() <= 60
            clock.elapsed += due - clock.monotonic()
        for vehicle in rt.status()["vehicles"]:
            assert vehicle["samples"] >= 1600 and not vehicle["gap_count"]
            print("PASS unattended samples", vehicle["samples"], "trips", vehicle["trips"],
                  "charges", vehicle["charges"], "gaps", vehicle["gap_count"], flush=True)
        for (ref, purpose), token in devices.items():
            result = saved[ref, purpose] = await read(client, ref, token, purpose, complete=True)
            print("PASS", purpose, "trip km", [x[1] for x in result[0]], "AC kWh", result[2],
                  "route points", result[3] or "denied", flush=True)
        for ref in rt.vehicles:
            assert saved[ref, "full"][:3] == saved[ref, "history"][:3]
        assert not rt.account.client.sent
    async with TestClient(TestServer(create_app(config, polling=False))) as client:
        rt = client.app[_RUNTIME]
        for (ref, purpose), token in devices.items():
            prior = saved[ref, purpose]
            assert await read(client, ref, token, purpose, complete=True, cursor=prior[-1]) == prior
        assert not rt.account.client.sent
        print("PASS encrypted restart retained IDs, distances, kWh, tracks, permissions and pairings", flush=True)


if __name__ == "__main__":
    clock = Clock()
    with tempfile.TemporaryDirectory(prefix="leapmore-clock-") as directory, ExitStack() as stack:
        stack.enter_context(patch.dict("os.environ", {"LEAPMORE_STUDIO_PROXY": "1"}))
        for mod in (account, collector, runtime, simulation):
            stack.enter_context(patch.object(mod, "time", clock))
        asyncio.run(test(Path(directory), clock))
