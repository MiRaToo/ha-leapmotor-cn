"""Run the release identity check unless only documentation changed on a branch."""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = "custom_components/leapmotor"


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()


def documentation_update() -> bool:
    """Recognize documentation-only work after a release, never for a tag build."""
    if os.environ.get("GITHUB_REF_TYPE") != "branch":
        return False
    version = json.loads((ROOT / COMPONENT / "manifest.json").read_text())["version"]
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        return False
    tag = "refs/tags/v" + version
    if not git("tag", "--list", "v" + version):
        return False
    if git("rev-parse", tag + "^{commit}") == git("rev-parse", "HEAD"):
        return False
    if subprocess.run(["git", "merge-base", "--is-ancestor", tag, "HEAD"], cwd=ROOT).returncode:
        return False
    if git("status", "--porcelain", "--untracked-files=no") or git("rev-parse", "HEAD") != os.environ["GITHUB_SHA"]:
        return False

    # Keep package inputs strict. Only leading documentation may differ in code.
    paths = git("diff", "--no-renames", "--name-only", "-z", tag, "HEAD", "--", ".",
                ":(exclude).gitignore", ":(exclude).github/", ":(exclude)README.md",
                ":(exclude,glob)docs/**/*.md", ":(exclude,glob)docs/**/*.evidence.json", ":(exclude)experiments/hosting/",
                ":(exclude)server/DOCKER.md", ":(exclude)server/STUDIO.md")
    for path in filter(None, paths.split("\0")):
        if not path.endswith((".py", ".ts")):
            return False
        if git("diff", "--summary", "--no-renames", tag, "HEAD", "--", path):
            return False

        def body(ref: str) -> bytes:
            source = subprocess.check_output(["git", "show", f"{ref}:{path}"], cwd=ROOT)
            if path.endswith(".ts"):
                return re.sub(rb"^(?://[^\n]*\n)+", b"", source)
            module = ast.parse(source)
            if ast.get_docstring(module) is None or module.body[0].lineno != 1:
                return source
            # Compare every byte after the initial module docstring.
            doc = module.body[0]
            lines = source.split(b"\n")
            lines[doc.end_lineno - 1] = lines[doc.end_lineno - 1][doc.end_col_offset:]
            return b"\n".join(lines[doc.end_lineno - 1:])

        if body(tag) != body("HEAD"):
            return False
    return True


if __name__ == "__main__":
    if documentation_update():
        print("Documentation update only. No release identity issued.")
    else:
        subprocess.run([sys.executable, "tools/build_identity.py"], cwd=ROOT, check=True)
