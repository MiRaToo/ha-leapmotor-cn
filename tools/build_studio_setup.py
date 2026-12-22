"""Build one offline HTML guide containing the exact ModelScope quick-upload ZIP."""
from __future__ import annotations

from argparse import ArgumentParser
from base64 import b64encode
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

if __package__:
    from . import build_studio
else:  # python -B tools/build_studio_setup.py <output.html>
    import build_studio

TEMPLATE = Path(__file__).with_name("studio_setup.html")


def _inline_hash(document: str, tag: str) -> str:
    opening, closing = f"<{tag}>", f"</{tag}>"
    if document.count(opening) != 1 or document.count(closing) != 1:
        raise ValueError(f"模板须包含唯一的内联 {tag}")
    content = document.split(opening, 1)[1].split(closing, 1)[0]
    return b64encode(sha256(content.encode()).digest()).decode("ascii")


def build(output: Path, root: Path = build_studio.ROOT) -> str:
    """Never read a local environment file or inject credentials into the page."""
    with TemporaryDirectory(prefix="leapmore-studio-") as scratch:
        archive = Path(scratch) / "upload.zip"
        digest = build_studio.build(archive, root=root, quick=True)
        payload = archive.read_bytes()

    document = TEMPLATE.read_text(encoding="utf-8")
    for name, value in (
        ("UPLOAD_B64", b64encode(payload).decode("ascii")),
        ("ZIP_SHA256", digest),
        ("ZIP_SIZE", f"{len(payload) / 1024:.0f} KiB"),
    ):
        marker = f"__{name}__"
        if document.count(marker) != 1:
            raise ValueError(f"模板须包含唯一的 {name} 占位符")
        document = document.replace(marker, value)
    # Hash after embedding the archive so the CSP also covers its exact bytes.
    for tag in ("style", "script"):
        marker = f"__{tag.upper()}_HASH__"
        if document.count(marker) != 1:
            raise ValueError(f"模板缺少 {tag} 安全策略")
        document = document.replace(marker, _inline_hash(document, tag))

    data = document.encode()
    with output.open("xb") as target:
        target.write(data)
    return sha256(data).hexdigest()


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="新建的 HTML 文件路径，已有文件不会被覆盖")
    args = parser.parse_args()
    print("SHA-256", build(args.output))
