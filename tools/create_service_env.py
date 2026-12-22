"""Generate secrets once. Never print them or replace an existing .env."""
from pathlib import Path
import os
import secrets


def create(path: Path):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as output:
        output.write(f"LEAPMORE_DATA_KEY={secrets.token_urlsafe(32)}\n")
        output.write(f"LEAPMORE_ADMIN_TOKEN={secrets.token_urlsafe(32)}\n")
        output.write("LEAPMORE_SIMULATE=1\nLEAPMORE_PUBLIC_URL=\n")


if __name__ == "__main__":
    try:
        create(Path(".env"))
    except FileExistsError:
        raise SystemExit("当前目录已有 .env，已保留。重建容器请使用原数据密钥。") from None
    print("已将两份独立密文写入当前目录的 .env。请私下备份，不要上传该文件。")
