#!/usr/bin/env python3
"""将 poller/api_client.py 同步为 HA 集成自带的 api.py 副本。

    python tools/sync_api.py          # 仅在内容变化时写入
    python tools/sync_api.py --check  # 不同步时退出码为 1
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "poller" / "api_client.py"
DST = ROOT / "custom_components" / "leapmotor" / "api.py"
BANNER = '''"""零跑汽车 API 客户端 —— **本文件由 tools/sync_api.py 从 poller/api_client.py 生成**。

不要直接改这里:改动会在下次同步时被覆盖。请改 poller/api_client.py, 然后跑
    python tools/sync_api.py
"""
'''


def render(src_text: str) -> str:
    """用生成文件提示替换源模块的文档字符串。"""
    body = src_text
    if body.startswith('"""'):
        end = body.find('"""', 3)
        if end != -1:
            body = body[end + 3:]
    return BANNER + body.lstrip("\n")


def main() -> int:
    check = "--check" in sys.argv
    if not SRC.exists():
        print(f"! 找不到源文件 {SRC}", file=sys.stderr)
        return 2
    want = render(SRC.read_text(encoding="utf-8"))
    have = DST.read_text(encoding="utf-8") if DST.exists() else ""
    if want == have:
        print("= 已同步:", DST.relative_to(ROOT))
        return 0
    if check:
        print(
            f"! {DST.relative_to(ROOT)} 与 poller/api_client.py 不同步;"
            " 请跑 python tools/sync_api.py",
            file=sys.stderr,
        )
        return 1
    DST.parent.mkdir(parents=True, exist_ok=True)
    DST.write_text(want, encoding="utf-8")
    print("> 已同步:", DST.relative_to(ROOT))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
