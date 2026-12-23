"""Build a reproducible ModelScope Studio or Docker Compose bundle. Nothing is uploaded."""
from __future__ import annotations

from argparse import ArgumentParser
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import re
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]


def files(root=ROOT, *, compose=False):
    result = {"README.md": "server/DOCKER.md" if compose else "server/STUDIO.md",
              "Dockerfile": "Dockerfile", ".dockerignore": ".dockerignore",
              "tools/check_history_export.py": "tools/check_history_export.py"}
    if compose:
        result.update({"compose.yaml": "compose.yaml", "tools/create_service_env.py": "tools/create_service_env.py"})
    for line in (root / ".dockerignore").read_text().splitlines():
        if not line.startswith("!"):
            continue
        source = line[1:]
        if not re.fullmatch(r"(?:LICENSE|server/(?:requirements\.txt|(?:leap/)?[a-z_]+\.py|"
                            r"static/(?:admin\.css|admin\.js|index\.html|studio\.html))|custom_components/leapmotor/(?:[a-z_]+\.py|manifest\.json))", source):
            raise ValueError("构建清单包含未允许的文件")
        result[source] = source
    for name, relative in sorted(result.items()):
        path = root / relative
        if path.resolve() != path or not path.is_file():
            raise ValueError("构建源缺失或路径含软链接")
        content = path.read_bytes()
        if name == "README.md":
            # The guide moves from server/ to the root alongside LICENSE in both bundles.
            content = content.replace(b"](../LICENSE)", b"](LICENSE)")
        if name == "Dockerfile" and not compose and b"LEAPMORE_STUDIO_PROXY=" not in content:
            entry = b'ENTRYPOINT ["python", "-m", "server"]'
            if content.count(entry) != 1:
                raise ValueError("魔搭启动入口已变化")
            content = content.replace(entry, b'ENTRYPOINT ["python", "-m", "server.studio_boot"]')
            # ModelScope reserves Authorization for its own gateway.
            content = content.replace(b"WORKDIR /opt/leapmore",
                                      b"ENV LEAPMORE_STUDIO_PROXY=1 LEAPMORE_STUDIO_TEMPLATE=1\nWORKDIR /opt/leapmore")
        yield name, content


def _write(archive, entries):
    for name, content in entries:
        entry = ZipInfo(name, date_time=(2020, 1, 1, 0, 0, 0))
        entry.external_attr = 0o100644 << 16
        archive.writestr(entry, content, compress_type=ZIP_DEFLATED, compresslevel=9)


def quick_upload(root=ROOT):
    """A flat selection for web upload. The inner ZIP is the complete inspectable source."""
    entries = dict(files(root))
    source = BytesIO()
    with ZipFile(source, "w") as archive:
        _write(archive, entries.items())
    data = source.getvalue()
    source_hash = sha256(data).hexdigest()
    docker = entries["Dockerfile"].decode()
    copies = [line for line in docker.splitlines() if line.startswith("COPY ")]
    if copies != ["COPY server/requirements.txt ./server/", "COPY LICENSE ./",
                  "COPY custom_components/leapmotor/ ./custom_components/leapmotor/", "COPY server/ ./server/"]:
        raise ValueError("Dockerfile 复制清单已变化，请先核对网页上传包")
    extract = ("COPY leapmore-source.zip /tmp/leapmore-source.zip\n"
               f"RUN echo '{source_hash}  /tmp/leapmore-source.zip' | sha256sum -c - "
               "&& python -m zipfile -e /tmp/leapmore-source.zip . && rm /tmp/leapmore-source.zip")
    docker = docker.replace(copies[0], extract)
    for copy in copies[1:]:
        docker = docker.replace(copy + "\n", "")
    yield "Dockerfile", docker.encode()
    yield "LICENSE", entries["LICENSE"]
    yield "README.md", entries["README.md"]
    yield "leapmore-source.zip", data


def build(output: Path, root=ROOT, *, compose=False, quick=False):
    if compose and quick:
        raise ValueError("请选择魔搭快捷包或 Docker Compose 包")
    entries = list(quick_upload(root) if quick else files(root, compose=compose))
    with ZipFile(output, "x") as archive:
        _write(archive, entries)
    return sha256(output.read_bytes()).hexdigest()


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="新的 .zip 路径，已有文件不会被覆盖")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--compose", action="store_true", help="为自管 Docker 准备 Compose 文件和配置工具")
    group.add_argument("--quick", action="store_true", help="生成魔搭网页一次多选的四个文件")
    args = parser.parse_args()
    print("SHA-256", build(args.output, compose=args.compose, quick=args.quick))
