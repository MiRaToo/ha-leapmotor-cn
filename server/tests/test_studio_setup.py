"""The offline Studio guide is a reproducible wrapper around the existing quick upload."""
from __future__ import annotations

from base64 import b64decode, b64encode
from hashlib import sha256
from html.parser import HTMLParser
from io import BytesIO
import re
from zipfile import ZipFile

import pytest

from tools import build_studio, build_studio_setup


class Page(HTMLParser):
    def __init__(self, document):
        super().__init__()
        self.elements = []
        self.feed(document)
        self.close()

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))

    def tags(self, name):
        return [attrs for tag, attrs in self.elements if tag == name]


@pytest.fixture(scope="module")
def guide(tmp_path_factory):
    folder = tmp_path_factory.mktemp("offline-studio")
    path = folder / "setup.html"
    digest = build_studio_setup.build(path)
    body = path.read_bytes()
    assert digest == sha256(body).hexdigest()
    return path, body.decode()


def test_embedded_bundle_is_byte_identical_to_quick_upload(guide, tmp_path):
    _, document = guide
    archive = tmp_path / "expected.zip"
    checksum = build_studio.build(archive, quick=True)
    encoded, = re.findall(r"const upload = '([A-Za-z0-9+/=]+)';", document)
    payload = b64decode(encoded, validate=True)
    assert payload == archive.read_bytes() and checksum in document
    with ZipFile(BytesIO(payload)) as bundle:
        assert sorted(bundle.namelist()) == ["Dockerfile", "LICENSE", "README.md", "leapmore-source.zip"]
        assert bundle.testzip() is None
        with ZipFile(BytesIO(bundle.read("leapmore-source.zip"))) as inner:
            assert inner.testzip() is None
            assert not any("studio_setup" in name or ".env" in name for name in inner.namelist())


def test_generation_is_reproducible_and_does_not_overwrite_files(guide, tmp_path):
    original, _ = guide
    second = tmp_path / "another.html"
    build_studio_setup.build(second)
    assert original.read_bytes() == second.read_bytes()
    with pytest.raises(FileExistsError):
        build_studio_setup.build(second)
    assert original.read_bytes() == second.read_bytes()
    assert list(tmp_path.iterdir()) == [second]


def test_no_autoload_or_inline_bypasses_and_exact_hashes(guide):
    _, document = guide
    page = Page(document)
    policy, = (m["content"] for m in page.tags("meta")
               if m.get("http-equiv") == "Content-Security-Policy")
    directives = {}
    for entry in policy.split(";"):
        key, value = entry.strip().split(" ", 1)
        assert key not in directives
        directives[key] = value
    expected = {name: "'none'" for name in ("default-src", "base-uri", "form-action", "connect-src", "object-src")}
    for tag in ("style", "script"):
        assert page.tags(tag) == [{}]
        text, = re.findall(f"<{tag}>(.*?)</{tag}>", document, re.S)
        digest = b64encode(sha256(text.encode()).digest()).decode("ascii")
        expected[tag + "-src"] = f"'sha256-{digest}'"
    assert directives == expected
    assert document.index("Content-Security-Policy") < document.index("<style>")
    assert {"name": "referrer", "content": "no-referrer"} in page.tags("meta")
    assert {"http-equiv": "x-dns-prefetch-control", "content": "off"} in page.tags("meta")
    for tag, attrs in page.elements:
        assert tag not in {"iframe", "object", "embed", "img", "audio", "video", "link", "base", "form"}
        assert not set(attrs).intersection({"src", "srcset", "ping", "style", "action"})
        assert not any(name.startswith("on") for name in attrs)
    assert not re.search(
        r"\b(?:fetch|XMLHttpRequest|WebSocket|EventSource|sendBeacon|localStorage|sessionStorage|"
        r"indexedDB|cookie|postMessage|eval|innerHTML|Math\.random|console|clipboard\.read(?:Text)?)\b",
        document,
    )


def test_only_explicit_platform_links_and_empty_masked_fields(guide):
    _, document = guide
    page = Page(document)
    external = [a for a in page.tags("a") if not a["href"].startswith("#")]
    assert [a["href"] for a in external] == [
        "https://modelscope.cn/studios/fork?target=Sumitt/leapmore-backend",
        "https://modelscope.cn/studios/create", "https://modelscope.cn/my/settings/token"]
    for anchor in external:
        assert anchor["target"] == "_blank" and anchor["referrerpolicy"] == "no-referrer"
        assert {"noopener", "noreferrer"} <= set(anchor["rel"].split())
    fields = page.tags("input")
    assert [field["id"] for field in fields] == ["data-key", "admin-token"]
    for field in fields:
        assert field["type"] == "password" and field["autocomplete"] == "off"
        assert "readonly" in field and "value" not in field and "name" not in field
    for phrase in ("不公开", "2 核", "8 GB", "7860", "Docker", "4 个文件", "仓库根目录",
                   "LEAPMORE_DATA_KEY", "LEAPMORE_ADMIN_TOKEN", "备份", "休眠", "持久存储",
                   "只读令牌", "完整连接", "仅同步记录", "仍可控车", "请勿分享"):
        assert phrase in document
    assert "一键部署" not in document
    ids = [attrs["id"] for _, attrs in page.elements if "id" in attrs]
    assert len(set(ids)) == len(ids)
    for _, attrs in page.elements:
        for key in ("for", "data-copy", "data-reveal", "aria-controls", "aria-labelledby"):
            if key in attrs:
                assert attrs[key] in ids
