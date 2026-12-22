"""Test the Studio ZIP on a local Docker engine, isolated from any phone or external network.

Use --seconds 5460 to cover the complete first drive with normal wall clocks.
The default duration is a fast startup/storage check. Only the service process runs
during sampling. Encrypted databases are inspected after the service has stopped.
"""
from __future__ import annotations

from argparse import ArgumentParser
import json
import os
from pathlib import Path
import secrets
import subprocess
import time


ROOT = Path(__file__).resolve().parents[1]
READ_RESULTS = """
from contextlib import closing
import json
import time
from server.storage import Config, Database
cfg = Config.from_env()
assert cfg.simulation and cfg.scenario == 'commute' and cfg.directory.is_dir()
with closing(Database(cfg)) as db:
    start = db.read('scenario_start')
    stats = []
    assert start and not db.devices()
    for options in db.read('vehicles').values():
        ref = options['ref']
        health = db.read('sampling:' + ref)
        trips = db.read('ledger:' + ref + ':trips', {}).get('trips', [])
        stats.append(dict(samples=health['samples'], gaps=health.get('gaps',0),
                          first_trips_km=[round(t['distance_km'],2) for t in trips[:2]],
                          completed_trips=len(trips), last_poll_seconds=round(health['last_at']/1000 - start)))
    print(json.dumps(dict(cars=stats, wall_seconds=round(time.time()-start), paired_devices=0)))
"""


def check(duration):
    if (os.environ.get("DOCKER_HOST", "unix:").split(":")[0] not in ("unix", "npipe")
            or os.environ.get("DOCKER_CONTEXT", "default") not in ("default", "desktop-linux")):
        raise SystemExit("仅支持本地 Docker。")
    name = "leapmore-studio-check-" + secrets.token_hex(12)
    variables = {"LEAPMORE_SIMULATE": "1", "LEAPMORE_SCENARIO": "commute",
                 "LEAPMORE_ADMIN_TOKEN": secrets.token_urlsafe(32), "LEAPMORE_DATA_KEY": secrets.token_urlsafe(32)}
    args = ("--network", "none", "--cap-drop", "ALL", "--no-healthcheck", "--read-only",
            "--security-opt", "no-new-privileges", "--tmpfs", "/tmp:mode=1777,size=32m,nosuid,nodev",
            "--mount", f"type=volume,source={name},target=/mnt/workspace",
            *(part for var in variables for part in ("--env", var)))

    def docker(*cmd, data=None, timeout=120):
        result = subprocess.run(["docker", *cmd], env={**os.environ, **variables}, cwd=ROOT,
                                capture_output=True, input=data, text=True, timeout=timeout)
        if result.returncode:
            raise RuntimeError(f"Docker {cmd[0]} 返回 {result.returncode}")
        return result.stdout.strip()

    docker("build", "-q", "-t", name, ".", timeout=600)
    created_volume = created_container = False
    try:
        docker("volume", "create", name)
        created_volume = True
        docker("create", "--name", name, *args, name)
        created_container = True
        docker("start", name)
        start = time.monotonic()
        print(json.dumps({"planned_seconds": duration, "network": "none", "health_checks": False,
                          "clock": "wall", "started_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}), flush=True)
        while (left := duration - (time.monotonic() - start)) > 0:
            time.sleep(min(left, 60 if left > 10 else 2))
            if docker("inspect", "-f", "{{.State.Running}}", name) != "true":
                raise RuntimeError("服务意外停止")
        docker("stop", "-t", "90", name)
        assert docker("inspect", "-f", "{{.State.ExitCode}}", name) == "0"
        result = json.loads(docker("run", "--rm", "-i", *args, "--entrypoint", "python", name, "-",
                                   data=READ_RESULTS))
        print(json.dumps(result), flush=True)
        assert len(result["cars"]) == 2
        for car in result["cars"]:
            assert car["samples"] >= max(1, duration // 65)
            assert car["last_poll_seconds"] >= duration - 75 and car["gaps"] == 0
            if duration >= 5400:
                assert car["samples"] > 550 and car["completed_trips"] >= 1
                assert 40 <= car["first_trips_km"][0] <= 43
    finally:
        if created_container:
            docker("rm", "-f", name)
        if created_volume:
            docker("volume", "rm", name)
        docker("image", "rm", name)


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=75)
    options = parser.parse_args()
    if not 5 <= options.seconds <= 86400:
        parser.error("测试时长应在 5 到 86400 秒之间")
    check(options.seconds)
