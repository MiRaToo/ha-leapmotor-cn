from __future__ import annotations

import errno
import logging
import os

from aiohttp import web
from sqlcipher3 import dbapi2 as db

from .http import create_app
from .storage import Config, ConfigurationError, StorageStartupError


def _startup_message(error):
    # Raw exception text may include an environment value, path or request.
    if isinstance(error, (ConfigurationError, StorageStartupError)):
        return str(error)
    if isinstance(error, OSError):
        if error.errno in (errno.ENOSPC, errno.EDQUOT):
            return "持久存储空间或配额不足，请检查磁盘和平台配额，保留原档案。"
        if error.errno in (errno.EADDRINUSE, errno.EADDRNOTAVAIL):
            return "无法监听服务地址，请检查 PORT、LEAPMORE_BIND 和端口占用情况。"
        if isinstance(error, PermissionError) or error.errno in (
                errno.EROFS, errno.ENOTDIR, errno.EEXIST, errno.EISDIR, errno.ENOENT):
            return "数据目录不可写或挂载异常。请核对 LEAPMORE_DATA_DIR 和运行用户的读写权限。"
    if isinstance(error, db.DatabaseError):
        return "无法打开加密档案。请核对原 LEAPMORE_DATA_KEY、持久目录的读写权限及剩余空间，保留原档案。"
    if isinstance(error, ValueError) and os.environ.get("LEAPMORE_STUDIO_PROXY", "0") not in ("0", "1"):
        return "LEAPMORE_STUDIO_PROXY 必须为 0 或 1。"
    return "请检查部署配置、持久目录挂载和加密档案。请勿删除原目录或重新生成数据密钥。"


def _port():
    try:
        port = int(os.environ.get("PORT", "7860"))
        if 1 <= port <= 65535:
            return port
    except ValueError:
        pass
    raise ConfigurationError("PORT 必须是 1 至 65535 的整数，默认端口为 7860。")


def _application():
    if os.environ.get("LEAPMORE_STUDIO_TEMPLATE") == "1" and os.environ.get("LEAPMORE_STUDIO_PROXY") == "1":
        from .studio_template import needs_setup, setup_app
        if needs_setup(os.environ):
            return setup_app()
    return create_app(Config.from_env())


def main():
    os.umask(0o077)
    # Upstream SDK diagnostics can contain account or vehicle information.
    logging.getLogger("server.leap").disabled = True
    logging.getLogger("server.leap").propagate = False
    logging.getLogger("server.leap").addHandler(logging.NullHandler())
    try:
        port = _port()
        web.run_app(_application(), host=os.environ.get("LEAPMORE_BIND", "127.0.0.1"),
                    port=port, access_log=None, print=None, handler_cancellation=False)
    except Exception as error:
        raise SystemExit("启动失败。" + _startup_message(error)) from None


if __name__ == "__main__":
    main()
