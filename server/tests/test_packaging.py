"""Rehearse local Studio packaging and fail-closed configuration without any platform account."""
from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
import secrets
from zipfile import ZipFile

import pytest

from server.storage import Config
from tools.build_studio import build, files
from tools.create_service_env import create


@pytest.fixture
def configured(monkeypatch, tmp_path):
    for key in tuple(os.environ):
        if key.startswith("LEAPMORE_"):
            monkeypatch.delenv(key)
    path = tmp_path / ".env"
    create(path)
    assert path.stat().st_mode & 0o777 == 0o600
    saved = path.read_bytes()
    with pytest.raises(FileExistsError):
        create(path)
    assert path.read_bytes() == saved
    for line in path.read_text().splitlines():
        monkeypatch.setenv(*line.split("=", 1))
    return tmp_path


def test_studio_startup_defaults(configured, monkeypatch):
    cfg = Config.from_env()
    assert cfg.simulation and cfg.directory == Path("/mnt/workspace/leapmore/simulation")
    assert cfg.scenario == "demo" and not cfg.restore_id and not cfg.test_origin
    assert len(cfg.key) == 32 and cfg.admin not in repr(cfg)
    monkeypatch.setenv("LEAPMORE_PUBLIC_URL", "https://studio.example.com:7443/recorder/")
    assert Config.from_env().public_url == "https://studio.example.com:7443/recorder"
    monkeypatch.setenv("LEAPMORE_SCENARIO", "commute")
    assert Config.from_env().directory.name == "commute"
    monkeypatch.setenv("LEAPMORE_SIMULATE", "0")
    with pytest.raises(ValueError):
        Config.from_env()


@pytest.mark.parametrize("url", ["http://test.example.org", "https://test.example.org:65536",
    "https://service:password@test.example.org", "https://test.example.org?", "https://test.example.org#",
    "https://test.example.org/path%2Fchild", "https://test.example.org/path%5Cchild", "https://two hosts",
    "https://test.example.org:", "https://test.example.org:0", "https://test.example.org:not-numeric",
    "https://%65xample.org", "https://test.example.org/\n", "https://example.org/a?code=demo", "///"])
def test_reject_ambiguous_public_url(configured, monkeypatch, url):
    monkeypatch.setenv("LEAPMORE_PUBLIC_URL", url)
    with pytest.raises(ValueError):
        Config.from_env()


def test_environment_isolation(configured, monkeypatch):
    for name, value in (
        ("LEAPMORE_ADMIN_TOKEN", os.environ["LEAPMORE_DATA_KEY"]),
        ("LEAPMORE_DATA_KEY", secrets.token_urlsafe(20)), ("LEAPMORE_ADMIN_TOKEN", "x"),
        ("LEAPMORE_SIMULATE", "false"), ("LEAPMORE_RESTORE_ID", "../.."), ("LEAPMORE_DATA_DIR", "data"),
        ("LEAPMORE_TEST_ORIGIN", "https://example.org"), ("LEAPMORE_PARKED_SECONDS", "10"),
        ("LEAPMORE_DRIVING_SECONDS", "2"), ("LEAPMORE_DRIVING_SECONDS", "61"),
    ):
        with monkeypatch.context() as change:
            change.setenv(name, value)
            with pytest.raises(ValueError):
                Config.from_env()
    monkeypatch.setenv("LEAPMORE_SIMULATE", "0")
    monkeypatch.setenv("LEAPMORE_TEST_ORIGIN", "http://127.0.0.1:5010")
    with pytest.raises(ValueError):
        Config.from_env()


def test_flat_upload_is_complete_and_only_studio_enables_the_gateway(tmp_path):
    source, compose = dict(files()), dict(files(compose=True))
    assert "server/volume_backup.py" in source.keys() & compose.keys()
    assert b"LEAPMORE_STUDIO_PROXY=1" in source["Dockerfile"]
    assert b"LEAPMORE_STUDIO_PROXY" not in compose["Dockerfile"]
    first, second = tmp_path / "upload.zip", tmp_path / "other.zip"
    assert build(first, quick=True) == build(second, quick=True)
    with pytest.raises(ValueError):
        build(tmp_path / "invalid.zip", quick=True, compose=True)
    with ZipFile(first) as outer:
        assert sorted(outer.namelist()) == ["Dockerfile", "LICENSE", "README.md", "leapmore-source.zip"]
        data = outer.read("leapmore-source.zip")
        docker = outer.read("Dockerfile").decode()
        assert sha256(data).hexdigest() in docker and "sha256sum -c -" in docker
        assert "ENV LEAPMORE_STUDIO_PROXY=1" in docker and "LEAPMORE_SIMULATE=1" in docker
        assert [s for s in docker.splitlines() if s.startswith("COPY ")] == [
            "COPY leapmore-source.zip /tmp/leapmore-source.zip"]
        with ZipFile(BytesIO(data)) as inner:
            assert inner.testzip() is None
            assert {n: inner.read(n) for n in inner.namelist()} == source
        assert b"LEAPMORE_ADMIN_TOKEN=" not in outer.read("Dockerfile")


def test_reproducible_zip_ignores_untracked_files_and_rejects_symlinks(tmp_path):
    src = tmp_path.resolve() / "source"
    src.mkdir()
    for name, content in files():
        path = src / ("server/STUDIO.md" if name == "README.md" else name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    first, second = tmp_path / "A.zip", tmp_path / "B.zip"
    sha = build(first, root=src)
    with pytest.raises(FileExistsError):
        build(first, root=src)
    for name in (".env", "server/fake.sqlite", "server/wip.py", "experiments.py", "server/b.leapmore-backup"):
        (src / name).write_text("not for deployment")
    assert build(second, root=src) == sha
    with ZipFile(first) as zipfile:
        assert zipfile.testzip() is None
        assert {"Dockerfile", ".dockerignore", "README.md", "LICENSE",
                "server/static/index.html", "custom_components/leapmotor/app_service.py",
                "tools/check_history_export.py"} <= set(zipfile.namelist())
        assert "compose.yaml" not in zipfile.namelist() and "tools/create_service_env.py" not in zipfile.namelist()
        assert b"sdk: docker" in zipfile.read("README.md")
        assert "LICENSE" in zipfile.namelist() and b"](LICENSE)" in zipfile.read("README.md")
        assert not any(b"not for deployment" in zipfile.read(name) for name in zipfile.namelist())
    # The self-hosted package has a separate guide and a local-only environment generator.
    compose = tmp_path / "compose.zip"
    for name, content in files(compose=True):
        path = src / ("server/DOCKER.md" if name == "README.md" else name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    assert build(compose, root=src, compose=True) != sha
    with ZipFile(compose) as zipped:
        assert zipped.testzip() is None
        assert {"compose.yaml", "tools/create_service_env.py", "tools/check_history_export.py"} <= set(zipped.namelist())
        assert ".env" not in zipped.namelist() and b"docker compose up" in zipped.read("README.md")
        assert "LICENSE" in zipped.namelist() and b"](LICENSE)" in zipped.read("README.md")
        assert b"sdk: docker" not in zipped.read("README.md")
    manifest = src / ".dockerignore"
    original = manifest.read_text()
    for path in (".env", "server/../.env", "server/b.leapmore-backup"):
        manifest.write_text(original + "\n!" + path + "\n")
        with pytest.raises(ValueError):
            list(files(root=src))
    manifest.write_text(original)
    (src / "server/account.py").rename(src / "server/original.py")
    (src / "server/account.py").symlink_to(src / ".env")
    with pytest.raises(ValueError):
        list(files(root=src))
