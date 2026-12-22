"""Startup feedback must identify the broken setting without logging its value."""
import errno
from pathlib import Path
import secrets
import subprocess
import sys

import pytest
from sqlcipher3 import dbapi2 as db

from server.__main__ import _startup_message
from server.storage import ProcessLock


@pytest.fixture
def env(tmp_path):
    return {"LEAPMORE_DATA_KEY": secrets.token_urlsafe(32),
            "LEAPMORE_ADMIN_TOKEN": secrets.token_urlsafe(32),
            "LEAPMORE_DATA_DIR": str(tmp_path / "private-location"),
            "LEAPMORE_SIMULATE": "1", "LEAPMORE_BIND": "127.0.0.1"}


def failed_start(env, expected):
    command = [sys.executable, "-B", "-m", "server"]
    result = subprocess.run(command, cwd=Path(__file__).resolve().parents[2], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)
    assert result.returncode != 0
    message = result.stdout.decode().strip()
    assert message.startswith("启动失败。") and expected in message and "\n" not in message
    for name in ("LEAPMORE_ADMIN_TOKEN", "LEAPMORE_DATA_KEY", "LEAPMORE_DATA_DIR"):
        assert not env.get(name) or env[name] not in message
    assert "private-marker" not in message and "private-location" not in message
    return message


@pytest.mark.parametrize("name", ["LEAPMORE_DATA_KEY", "LEAPMORE_ADMIN_TOKEN"])
def test_missing_secret(env, name):
    del env[name]
    assert "运行时密文" in failed_start(env, name)


@pytest.mark.parametrize("name,value", [
    ("LEAPMORE_DATA_KEY", "private-marker"),
    ("LEAPMORE_ADMIN_TOKEN", "private-marker"),
    ("LEAPMORE_PUBLIC_URL", "https://private-marker.invalid:private-marker"),
    ("LEAPMORE_DRIVING_SECONDS", "private-marker"),
    ("LEAPMORE_STUDIO_PROXY", "private-marker"),
    ("PORT", "private-marker"),
])
def test_malformed_setting_does_not_echo_value(env, name, value):
    env[name] = value
    failed_start(env, name)


def test_reused_secret_requests_new_admin_not_new_data_key(env):
    env["LEAPMORE_ADMIN_TOKEN"] = env["LEAPMORE_DATA_KEY"]
    assert "保留数据密钥" in failed_start(env, "LEAPMORE_ADMIN_TOKEN")


def test_unusable_data_mount_is_reported_without_paths(env):
    mount = Path(env["LEAPMORE_DATA_DIR"])
    mount.write_text("private-marker")
    failed_start(env, "LEAPMORE_DATA_DIR")
    assert mount.read_text() == "private-marker"


def test_running_owner_does_not_lose_lock(env):
    owner = ProcessLock(Path(env["LEAPMORE_DATA_DIR"]) / "simulation")
    try:
        failed_start(env, "一个副本")
    finally:
        owner.close()


@pytest.mark.parametrize("problem,label", [
    (PermissionError("private-marker"), "读写权限"),
    (OSError(errno.EROFS, "private-marker"), "不可写"),
    (OSError(errno.ENOSPC, "private-marker"), "配额"),
    (OSError(errno.EADDRINUSE, "private-marker"), "PORT"),
    (db.DatabaseError("private-marker"), "LEAPMORE_DATA_KEY"),
    (RuntimeError("private-marker"), "请勿删除"),
])
def test_startup_problems_use_only_safe_instructions(problem, label):
    message = _startup_message(problem)
    assert label in message and "private-marker" not in message
