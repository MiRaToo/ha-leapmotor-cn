"""Local-only large media fixture for the paired app. Serves deterministic inert ZIPs."""
from __future__ import annotations

from argparse import ArgumentParser
import asyncio
from contextlib import suppress
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import re
import secrets
import signal
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile, ZipInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def package(name):
    # The second ZIP starts in the middle of a response. Total size exceeds 40 pages.
    count = 11 if name == "h5" else 12
    data = (bytes(range(256)) if name == "h5" else bytes(reversed(range(256)))) * (count * 4096)
    buffer = BytesIO()
    with ZipFile(buffer, "w") as output:
        output.writestr(ZipInfo(name + ".bin"), data)
    return buffer.getvalue()


def expected():
    return {kind: sha256(package(kind)).hexdigest() for kind in ("h5", "src")}


def attach(client):
    from server.simulation import FakeClient, SAMPLE_VIN
    assert isinstance(client, FakeClient)
    previous = client.car_call

    def car_call(path, params):
        if path != "v3/api/carpicture/3d/key":
            return previous(path, params)
        assert params["vin"] == SAMPLE_VIN
        return {"code": 0, "data": {"vin": SAMPLE_VIN, "modelType": 3, "modelVersion": "1.1",
                "h5Key": "fixture-h5", "srcKey": "fixture-src",
                "modelParam": {"carType": "C10", "year": 2025, "colorCode": "DEMO"}}}

    def fetch(vin, key, max_bytes, **_):
        assert vin == SAMPLE_VIN and key in ("fixture-h5", "fixture-src")
        return package(key.split("-")[1])[:max_bytes]

    client.car_call = car_call
    client.fetch_asset_zip = fetch


async def serve(root, options):
    from aiohttp import web
    from server.http import create_app, _RUNTIME
    from server.storage import Config

    config = Config(root / "simulation", secrets.token_bytes(32), secrets.token_urlsafe(32), True,
                    test_origin=options.origin)
    app = create_app(config, polling=False)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, stop.set)
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        runtime = app[_RUNTIME]
        attach(runtime.account.client)
        ref = next(iter(runtime.vehicles))
        ticket = await runtime.admin("invite", {"grants": {ref: ["state", "media"]}})
        public = {"code": ticket["code"], "url": "http://127.0.0.1:" + str(runner.addresses[0][1]),
                  "packages": await asyncio.to_thread(expected)}
        with options.credentials.open("x") as output:
            json.dump(public, output)
            identity = os.fstat(output.fileno())
        print("READY simulated media", flush=True)
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), 180)
        if options.credentials.is_file() and os.path.samestat(identity, options.credentials.lstat()):
            options.credentials.unlink()
    finally:
        await runner.cleanup()
        loop.remove_signal_handler(signal.SIGTERM)


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--origin", required=True)
    parser.add_argument("--credentials", type=Path, required=True)
    args = parser.parse_args()
    match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})", args.origin)
    if not match or int(match[1]) > 65535:
        parser.error("A loopback test origin is required")
    os.umask(0o077)
    with TemporaryDirectory(prefix="leapmore-media-") as folder:
        asyncio.run(serve(Path(folder), args))
