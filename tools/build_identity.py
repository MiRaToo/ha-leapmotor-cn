"""Print the source identity of a clean, fully checked-out review or release."""
from __future__ import annotations

import ast
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = "custom_components/leapmotor"


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()


def identity() -> dict:
    commit = git("rev-parse", "HEAD")
    if git("status", "--porcelain", "--untracked-files=no"):
        raise ValueError("Commit tracked changes before identifying a build")
    if os.environ.get("GITHUB_SHA", commit) != commit:
        raise ValueError("Checkout differs from the requested commit")
    if git("rev-parse", "--is-shallow-repository") == "true":
        raise ValueError("Version checks need a full checkout with tags")
    version = json.loads((ROOT / COMPONENT / "manifest.json").read_text())["version"]
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("Expected three numeric version components")
    tag = "v" + version
    if git("tag", "--list", tag) and git("rev-list", "-1", tag) != commit:
        raise ValueError(f"{tag} already identifies different source")
    if os.environ.get("GITHUB_REF_TYPE") == "tag" and os.environ.get("GITHUB_REF_NAME") != tag:
        raise ValueError(f"Expected tag {tag}")
    protocol = ast.parse((ROOT / COMPONENT / "sync_archive.py").read_text())
    constants = {stmt.targets[0].id: ast.literal_eval(stmt.value) for stmt in protocol.body
                 if isinstance(stmt, ast.Assign) and isinstance(stmt.targets[0], ast.Name)
                 and stmt.targets[0].id in {"PROTOCOL_VERSION", "FIELD_SCHEMA"}}
    return {
        "version": version, "commit": commit,
        "trees": {path: git("rev-parse", f"HEAD:{path}") for path in
                  (COMPONENT, COMPONENT + "/www", "server", "poller")},
        "protocol": constants["PROTOCOL_VERSION"], "fields": constants["FIELD_SCHEMA"],
        "sha256": {path: hashlib.sha256((ROOT / path).read_bytes()).hexdigest() for path in
                   (COMPONENT + "/app_service.py", COMPONENT + "/sync_archive.py",
                    COMPONENT + "/app_history.py", "server/requirements.txt", "package-lock.json")},
    }


if __name__ == "__main__":
    print(json.dumps(identity(), sort_keys=True, indent=2))
