"""Disposable paired-phone fixture, used only by the Android interoperability tests."""
import asyncio
import json
from pathlib import Path
import secrets
import socket
import sys
import tempfile


class TestApproval:
    """Returns only an inert marker. No cloud fallback and no real key material."""
    corebluetooth = True

    def __init__(self, family):
        self.family = family
        self.count = 0

    @staticmethod
    def ready(coordinator):
        return (coordinator.vin == "TEST0000000000001"
                and coordinator.client.session.account_id == "simulation"
                and coordinator.client.session.device_id == "simulator")

    async def prepare(self, coordinator, vehicle, phone_key, *, discovery=False):
        assert self.ready(coordinator) and len(phone_key) == 124
        assert vehicle["vin"] == coordinator.vin and vehicle["carType"] == self.family
        print("SIMULATED_DISCOVERY" if discovery else "SIMULATED_ADDRESS", flush=True)
        return "local-fixture"

    async def enroll(self, coordinator, vehicle, prepared, *, before_send, recovery):
        await before_send()
        assert self.ready(coordinator) and prepared == "local-fixture"
        self.count += 1
        import os
        # Only the lost-record scenario exercises a second, explicitly approved sync.
        assert self.count <= (2 if os.environ.get("LEAPMORE_TEST_RECOVERY") == "1" else 1)
        print("SIMULATED_APPROVAL", flush=True)
        return {"fixture": "not-a-vehicle-key"}


def local_only(event, args):
    if event in ("socket.bind", "socket.connect") and args[0].family in (socket.AF_INET, socket.AF_INET6):
        if args[1][0] != "127.0.0.1":
            raise RuntimeError("Only loopback is allowed in this fixture")


async def run(folder):
    # Run with cwd set to the unpacked Studio or Compose bundle.
    sys.path.insert(0, str(Path.cwd()))
    from aiohttp.test_utils import TestServer
    from server.http import create_app, _RUNTIME
    from server.storage import Config

    cfg = Config(folder / "simulation", secrets.token_bytes(32), secrets.token_urlsafe(32), True)
    async with TestServer(create_app(cfg, polling=False), host="127.0.0.1") as server:
        runtime = server.app[_RUNTIME]
        runtime.service._phones.provider = TestApproval("C11")
        runtime.account.client.vehicles[0].car_type = "C11"
        runtime.account.client.vehicles[0].series_name = "C11"
        vehicle = next(c for c in runtime.vehicles.values() if TestApproval.ready(c))
        grant = {vehicle.ref: ["state", "bluetooth", "control", "bluetooth_key"]}
        invitation = await runtime.admin("invite", {"grants": grant})
        print(json.dumps({"url": str(server.make_url("/")).rstrip("/"), "code": invitation["code"]}), flush=True)
        assert await asyncio.wait_for(asyncio.to_thread(sys.stdin.readline), timeout=90) == "stop\n"


if __name__ == "__main__":
    sys.addaudithook(local_only)
    with tempfile.TemporaryDirectory(prefix="studio-phone-") as folder:
        asyncio.run(run(Path(folder)))
