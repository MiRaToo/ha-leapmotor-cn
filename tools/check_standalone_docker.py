"""Disposable Compose integration test. Always uses local simulation and a unique volume."""
from __future__ import annotations

import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import tempfile
import time
from urllib.error import HTTPError
from urllib.request import Request, build_opener, HTTPRedirectHandler, ProxyHandler
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def main():
    project = "leapmore-check-" + secrets.token_hex(8)
    admin, key = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        port = server.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    opener = build_opener(ProxyHandler({}), NoRedirect())
    if (os.environ.get("DOCKER_HOST", "unix:").split(":")[0] not in ("unix", "npipe")
            or os.environ.get("DOCKER_CONTEXT", "default") not in ("default", "desktop-linux")):
        raise SystemExit("仅支持本地 Docker。")

    def compose(*args, ok=True, **changes):
        env = {**os.environ, "LEAPMORE_SIMULATE": "1", "LEAPMORE_ADMIN_TOKEN": admin, "LEAPMORE_DATA_KEY": key,
               "LEAPMORE_RESTORE_ID": "", "LEAPMORE_SCENARIO": "demo", "LEAPMORE_PUBLIC_URL": "", "LEAPMORE_LOCAL_PORT": str(port), **changes}
        proc = subprocess.run(["docker", "compose", "--env-file", blank, "-p", project, "-f", "compose.yaml",
                               "-f", override, *args],
                              env=env, cwd=ROOT, capture_output=True, timeout=420)
        if ok and proc.returncode:
            raise RuntimeError(f"Compose {args[0]} 失败，退出码 {proc.returncode}")
        if not ok and not proc.returncode:
            raise RuntimeError(f"Compose {args[0]} 未按预期拒绝")
        return proc.stdout + proc.stderr

    def post(op, fields=None, token=admin, expect=200):
        prefix = "/admin/v1/" if token == admin else "/api/v1/"
        binary = isinstance(fields, bytes)
        headers = {"Content-Type": "application/octet-stream" if binary else "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        data = fields if binary else json.dumps(fields or {}).encode()
        try:
            with opener.open(Request(base + prefix + op, data=data, headers=headers), timeout=40) as response:
                status = response.status
                payload = response.read()
        except HTTPError as error:
            status = error.code
            payload = error.read()
        if status != expect:
            raise RuntimeError(f"{op} 返回 {status}，预期 {expect}")
        if status == 200 and op == "backup":
            return payload
        return json.loads(payload)["result" if expect == 200 else "error"]

    def ready():
        for _ in range(100):
            try:
                with opener.open(base + "/healthz", timeout=1) as response:
                    if json.load(response) == {"ready": True}:
                        if post("status").get("simulated") is not True:
                            raise RuntimeError("拒绝访问非模拟实例")
                        return
            except OSError:
                pass
            time.sleep(0.25)
        raise RuntimeError("容器未就绪")

    with tempfile.TemporaryDirectory() as directory:
        blank = str(Path(directory) / "empty.env")
        Path(blank).touch(mode=0o600)
        override = str(Path(directory) / "test.yaml")
        # Never replace a user's leapmore-personal:local tag, even when testing a new build.
        Path(override).write_text(f"services:\n  leapmore:\n    image: {project}:test\n")
        try:
            compose("up", "-d", "--build", "--force-recreate")
            ready()
            status = post("status")
            assert len(status["vehicles"]) == 2 and status["archive_ready"]
            ref = status["vehicles"][1]["vehicle_ref"]
            invitation = post("invite", {"grants": {ref: ["state", "mileage", "control"]}})
            did = str(uuid4())
            credential = post("pair", {"code": invitation["code"], "device_id": did}, None)
            token = credential["token"]
            vehicles = post("vehicles", {}, token)
            assert len(vehicles) == 1 and vehicles[0]["id"] == ref
            vin = vehicles[0]["vin"]
            target = {"vehicle_ref": ref, "vin": vin}
            state = post("state", {"vehicle_ref": ref}, token)
            assert state.get("latitude") is None and state["controlAllowed"] is True
            trips = post("history/trips/list", target, token)["trips"]
            charges = post("history/charging/history", target, token)["sessions"]
            assert trips and charges
            rid = str(uuid4())
            command = {**target, "pin": "246810", "command": {"kind": "find"}, "request_id": rid,
                       "expires_at": int(time.time() * 1000) + 85000}
            assert post("control/submit", command, token)["msgId"] == rid
            query = {"vehicle_ref": ref, "request_id": rid}
            assert post("control/status", query, token) == "confirmed"
            print("通过　双车授权隔离、模拟指令与回执、行程和充电")
            # Only this freshly generated simulation project is touched.
            compose("kill", "-s", "SIGKILL", "leapmore")
            compose("up", "-d", "--force-recreate")
            ready()
            assert post("vehicles", {}, token)[0]["id"] == ref
            assert post("history/trips/list", target, token)["trips"] == trips
            assert post("control/status", query, token) == "confirmed"
            post("control/submit", command, token, 502)
            print("通过　异常停机、替换容器、设备保留、指令不重发")
            # A second container must neither take over a live volume nor open it using a wrong key.
            compose("run", "--rm", "--no-deps", "leapmore", ok=False)
            backup = post("backup", {"confirm": "export"})
            assert backup.startswith(b"PK") and len(backup) > 4096
            assert all(word.encode() not in backup for word in (key, admin, token, vin, invitation["code"]))
            post("restore", backup[:90], expect=400)
            ref_id = post("restore", backup)["restore_id"]
            assert post("vehicles", {}, token)[0]["id"] == ref
            compose("stop")
            compose("run", "--rm", "--no-deps", "leapmore", ok=False, LEAPMORE_DATA_KEY=secrets.token_urlsafe(32))
            print("通过　卷互斥、错误密钥拒绝、加密备份与损坏文件拒绝")
            compose("up", "-d", "--force-recreate", LEAPMORE_RESTORE_ID=ref_id)
            ready()
            fresh = post("status")
            assert not fresh["devices"] and len(fresh["vehicles"]) == 2
            assert all(not car["record"] and car["trips"] and car["charges"] for car in fresh["vehicles"])
            post("vehicles", {}, token, 401)
            log = compose("logs", "--no-color")
            assert all(word.encode() not in log for word in (key, admin, token, vin, invitation["code"]))
            compose("up", "-d", "--force-recreate")
            ready()
            assert post("vehicles", {}, token)[0]["id"] == ref
            post("revoke", {"device_id": did})
            post("vehicles", {}, token, 401)
            print("通过　恢复隔离、默认暂停采集、旧授权拒绝、切回与撤权")
        finally:
            compose("down", "--volumes", "--remove-orphans", "--rmi", "all")


if __name__ == "__main__":
    main()
