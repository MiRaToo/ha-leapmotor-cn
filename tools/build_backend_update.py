"""Prepare a signed backend release in a NEW local output folder. Never publishes."""
from argparse import ArgumentParser
from hashlib import sha256
from pathlib import Path
import tempfile

from cryptography.hazmat.primitives.serialization import load_pem_private_key

from server.updates import BACKEND_VERSION, DEPENDENCIES, canonical, check_bundle
from tools.build_studio import ROOT, build


def stage(output, key, notes, *, root=ROOT, release=BACKEND_VERSION):
    if output.exists():
        raise FileExistsError(output)
    with tempfile.TemporaryDirectory(dir=output.parent) as scratch:
        folder = Path(scratch) / "backend"
        package = folder / f"v{release}" / "leapmore-source.zip"
        package.parent.mkdir(parents=True)
        build(package, root=root)
        data = package.read_bytes()
        doc = dict(schema=1, format=1, version=release, notes=notes, requirements=DEPENDENCIES,
                   sha256=sha256(data).hexdigest(), size=len(data))
        doc["signature"] = key.sign(canonical(doc)).hex()
        check_bundle(data, doc)
        (folder / "latest.json").write_bytes(canonical(doc) + b"\n")
        folder.rename(output)


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--key", type=Path, required=True)
    parser.add_argument("--note", action="append", required=True)
    args = parser.parse_args()
    if args.key.is_symlink() or args.key.stat().st_mode & 0o077:
        parser.error("请使用仅所有者可读的独立私钥文件")
    stage(args.output, load_pem_private_key(args.key.read_bytes(), None), args.note)
