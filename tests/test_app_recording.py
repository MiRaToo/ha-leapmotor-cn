"""Use the offline standalone runtime when its optional dependencies are installed."""
import asyncio
import secrets
import time
from uuid import uuid4

import pytest

pytest.importorskip("sqlcipher3")
from server.runtime import Runtime
from server.simulation import FakeClient, sample_frame
from server.storage import Config


def test_recording_status_tracks_stored_samples_per_vehicle_and_history_device(tmp_path):
    async def run():
        rt = Runtime(Config(tmp_path / "commute", secrets.token_bytes(32), secrets.token_urlsafe(32),
                            simulation=True, scenario="commute"))
        try:
            client = rt.account.client
            assert isinstance(client, FakeClient)
            await rt.start(polling=False)
            first, second = rt.vehicles.values()

            async def pair(history=False):
                grants = {first.ref: ["state", "mileage"], second.ref: ["state", "mileage"]}
                invite = await rt.admin("invite", {"grants": grants})
                body = {"code": invite["code"], "device_id": str(uuid4())}
                if history:
                    body["purpose"] = "history"
                return rt.db.pair(body)["token"]

            normal = await pair()
            records = await pair(True)

            async def status(token):
                vehicles = await rt.service.handle("vehicles", {}, token)
                return {row["id"]: row["recording"] for row in vehicles}

            async def refresh():
                return await rt.service.handle("state", {"vehicle_ref": first.ref, "refresh": True}, normal)

            initial = await status(records)
            assert initial[first.ref] == initial[second.ref] == {
                "enabled": True, "collecting": False, "archiveReady": True, "lastSampleAt": None,
                "gapCount": 0, "problem": None}
            client.frames[first.vin] = sample_frame(first.vin, time.time() - 10)
            before = await refresh()
            active = await status(records)
            assert active == await status(normal) and active[second.ref] == initial[second.ref]
            assert active[first.ref]["collecting"] and active[first.ref]["lastSampleAt"] == before["receivedAt"]
            await refresh()
            assert await status(records) == active and first.sampling["samples"] == 1
            await rt.admin("record", {"vehicle_ref": first.ref, "record": False, "capacity": 67})
            client.frames[first.vin] = sample_frame(first.vin, time.time() - 5)
            assert (await refresh())["reportedAt"] > before["reportedAt"]
            paused = (await status(records))[first.ref]
            assert paused == {**active[first.ref], "enabled": False, "collecting": False}
            await rt.admin("record", {"vehicle_ref": first.ref, "record": True, "capacity": 67})
            await refresh()
            assert (await status(records))[first.ref] == {**paused, "enabled": True}
            assert not client.sent
        finally:
            await rt.close()

    asyncio.run(run())
