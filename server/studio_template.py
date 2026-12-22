"""Read-only instructions for the public ModelScope template and unconfigured forks."""
from base64 import b64encode
from hashlib import sha256
from pathlib import Path

from aiohttp import web


def needs_setup(env):
    # The two labels register variable names on the platform's fork form. Neither
    # is a valid credential. Fail closed on partial or inconsistent deployments.
    return (env.get("LEAPMORE_SIMULATE", "1") == "1"
            and env.get("LEAPMORE_DATA_KEY", "") in ("", "COPY_DATA_KEY")
            and env.get("LEAPMORE_ADMIN_TOKEN", "") in ("", "COPY_ADMIN_TOKEN"))


def _integrity(text, element):
    body = text.split(f"<{element}>", 1)[1].split(f"</{element}>", 1)[0]
    return "'sha256-" + b64encode(sha256(body.encode()).digest()).decode("ascii") + "'"


def setup_app():
    # Intentionally separate from the private API. No runtime, database,
    # account, pairing, telemetry, upload handlers or access to the data volume.
    app = web.Application(client_max_size=1024)
    text = Path(__file__).with_name("static").joinpath("studio.html").read_text(encoding="utf-8")
    csp = ("default-src 'none'; base-uri 'none'; object-src 'none'; connect-src 'none'; form-action 'none'; "
           "frame-ancestors https://www.modelscope.cn https://modelscope.cn; "
           f"script-src {_integrity(text, 'script')}; style-src {_integrity(text, 'style')}")
    headers = {"Cache-Control": "no-store", "Content-Security-Policy": csp, "Referrer-Policy": "no-referrer",
               "X-Content-Type-Options": "nosniff", "Permissions-Policy": "camera=(), microphone=(), geolocation=()"}

    async def index(_request):
        return web.Response(text=text, content_type="text/html", headers=headers)

    async def health(_request):
        return web.json_response({"status": "template"}, headers=headers)

    app.router.add_get("/", index)
    app.router.add_get("/healthz", health)
    return app
