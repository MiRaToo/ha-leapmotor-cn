"""Local interactive acceptance test. Run python -B -m server.tests.check_admin_browser."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from aiohttp import ClientSession
from aiohttp.test_utils import TestClient, TestServer

from server.account import Account
from server.http import _RUNTIME, create_app
from server.tests.test_account import Provider
from server.tests.test_service import settings


class Page:
    """One isolated Chromium tab, with one outstanding command at a time."""

    def __init__(self, ws):
        self.ws = ws
        self.sequence = 0
        self.confirm = None

    async def send(self, method, **params):
        self.sequence += 1
        await self.ws.send_json({"id": self.sequence, "method": method, "params": params})
        while True:
            # A cold browser profile may still be starting the renderer on the first navigation.
            reply = await self.ws.receive_json(timeout=30 if method == "Page.navigate" else 10)
            if reply.get("method") == "Page.javascriptDialogOpening":
                assert self.confirm is not None and reply["params"]["type"] == "confirm"
                await self.ws.send_json({"id": 0, "method": "Page.handleJavaScriptDialog",
                                         "params": {"accept": self.confirm}})
                self.confirm = None
            if reply.get("method") == "Runtime.exceptionThrown":
                raise AssertionError("Management page raised an exception")
            if reply.get("id") == self.sequence:
                assert "error" not in reply, method
                return reply["result"]

    async def read(self, expression):
        reply = await self.send("Runtime.evaluate", expression=expression, returnByValue=True)
        assert "exceptionDetails" not in reply, "Management page evaluation failed"
        return reply["result"].get("value")

    async def wait(self, condition):
        for _ in range(120):
            if await self.read(condition):
                return
            await asyncio.sleep(.05)
        raise AssertionError("Management page did not reach expected state: " + condition)

    async def click(self, selector, *, confirm=None):
        self.confirm = confirm
        point = await self.read("""(() => {
          const el = document.querySelector(%s);
          if (!el || el.disabled) return null;
          el.scrollIntoView({block:'center'});
          const r = el.getBoundingClientRect(), x = r.left+r.width/2, y = r.top+r.height/2;
          return el.contains(document.elementFromPoint(x,y)) ? {x,y} : null;
        })()""" % json.dumps(selector))
        assert point, "Control not clickable: " + selector
        for kind in ("mousePressed", "mouseReleased"):
            await self.send("Input.dispatchMouseEvent", type=kind, button="left", clickCount=1, **point)
        await self.read("document.readyState")
        assert self.confirm is None, "Expected a confirmation dialog"

    async def layout(self, width):
        await self.send("Emulation.setDeviceMetricsOverride", width=width, height=720,
                        deviceScaleFactor=1, mobile=width < 700)
        assert await self.read("document.documentElement.scrollWidth") <= width, f"overflow at {width}px"
        assert await self.read("""Array.from(document.querySelectorAll('.device-access button')).every(el => {
          const r = el.getBoundingClientRect();
          return r.left >= 0 && r.right <= innerWidth && r.height >= 40;
        })"""), f"unusable device buttons at {width}px"


@asynccontextmanager
async def browser(root):
    executable = (os.getenv("LEAPMORE_TEST_CHROMIUM") or shutil.which("chromium") or shutil.which("google-chrome")
                  or "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge")
    profile = root / "profile"
    process = await asyncio.create_subprocess_exec(
        executable, "--headless", "--no-first-run", "--no-default-browser-check", "--disable-extensions",
        "--disable-gpu", "--password-store=basic", "--use-mock-keychain",
        "--disable-background-networking", "--disable-component-update", "--disable-sync", "--no-proxy-server",
        "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
        "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=0", f"--user-data-dir={profile}",
        "about:blank", stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        env={"HOME": str(root), "TMPDIR": str(root), "PATH": os.defpath})
    try:
        port_file = profile / "DevToolsActivePort"
        async with asyncio.timeout(12):
            while not port_file.exists():
                assert process.returncode is None, "Chromium startup failed"
                await asyncio.sleep(.05)
            port = int(port_file.read_text().splitlines()[0])
        async with ClientSession(trust_env=False) as http:
            async with http.put(f"http://127.0.0.1:{port}/json/new?about:blank", allow_redirects=False) as result:
                target = (await result.json())["id"]
            async with http.ws_connect(f"ws://127.0.0.1:{port}/devtools/page/{target}") as ws:
                tab = Page(ws)
                await tab.send("Runtime.enable")
                await tab.send("Page.enable")
                yield tab
    finally:
        if process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), 5)
            except TimeoutError:
                process.kill()
                await process.wait()


async def exercise_capacity(page, runtime):
    cars = list(runtime.vehicles.values())
    forms = "document.querySelectorAll('#vehicles form')"
    first = f"{forms}[0].elements.capacity"
    second = f"{forms}[1].elements"
    assert await page.read(f"""['1','300','28.45','0.99','300.01','28.456',''].map(value => {{
        const input = {first};
        input.value = value;
        return input.checkValidity();
    }})""") == [True, True, True, False, False, False, False]

    async def snapshot():
        # The fixture is small enough for one page, including collector start/stop events.
        rows = []
        for car in cars:
            archive = await car.archive("bootstrap", car.sync_vehicle_id, None, 200)
            assert not archive["has_more"] and car.trips.trips and car.charges.sessions
            rows.append(archive["items"])
        return rows

    async def save(number, capacity):
        await page.click(f"#vehicles form:nth-of-type({number}) button")
        await page.wait(f"document.querySelector('#notice').textContent.includes(' {capacity} kWh')")
        stored = runtime.db.read("vehicles")
        target = cars[number - 1]
        assert stored[target.vin]["capacity"] == target.trips.capacity_kwh == target.charges.capacity == capacity
        return [(stored[car.vin]["capacity"], stored[car.vin]["record"]) for car in cars]

    # The switch commits immediately, even with unsaved (or invalid) capacity fields.
    await page.click("#vehicles form:first-child summary")
    await page.click("#vehicles form:nth-of-type(2) summary")
    await page.read(f"{second}.capacity.value = '52.37'")
    await page.click("#diagnose")
    await page.wait("document.querySelectorAll('.diagnosis').length === 2")
    assert await page.read(f"{second}.capacity.value === '52.37' && {second}.capacity.closest('details').open")
    for width in (320, 390, 768, 1100, 320):
        await page.layout(width)
    await page.read("""window.savedFetch = window.fetch;
        window.fetch = () => Promise.reject(new TypeError('offline'))""")
    await page.click("#diagnose")
    await page.wait("document.querySelector('#diagnostic-status').textContent.includes('未取得最新状态')")
    assert await page.read(f"{second}.capacity.value === '52.37' && !document.querySelector('#vehicles').inert")
    await page.read("window.fetch = window.savedFetch")
    await page.click("#vehicles form:nth-of-type(2) input[type=checkbox]")
    await page.wait("document.querySelector('#notice').textContent.includes('后台记录已关闭')")
    assert runtime.db.read("vehicles")[cars[1].vin]["record"] is False
    assert runtime.db.read("vehicles")[cars[1].vin]["capacity"] == 67
    assert await page.read(f"{second}.capacity.value === '52.37' && !{second}.record.checked")
    assert await page.read("document.querySelector('#record-count').textContent === '1 辆已开启'")
    # If the write fails, re-read the server value and keep unsaved capacity.
    await page.read("""window.originalFetch = window.fetch;
        window.fetch = (url, init) => url.endsWith('/record')
          ? Promise.reject(new TypeError('offline')) : originalFetch(url, init)""")
    await page.click("#vehicles form:nth-of-type(2) input[type=checkbox]")
    await page.wait("document.querySelector('#notice').textContent.includes('设置未生效')")
    assert await page.read(f"{second}.capacity.value === '52.37' && !{second}.record.checked")
    await page.read("window.fetch = window.originalFetch")
    await page.click("#vehicles form:first-child input[type=number]")
    await page.send("Input.insertText", text="28.45")
    before = await snapshot()
    assert await save(1, 28.45) == [(28.45, True), (67, False)]
    assert await snapshot() == before
    assert await page.read(f"{second}.capacity.value === '52.37' && !{second}.record.checked")

    # A capacity-only update must leave car 2 paused.
    assert await save(2, 52.37) == [(28.45, True), (52.37, False)]
    before = await snapshot()
    await page.read(f"{second}.capacity.value = '52.39'")
    assert await save(2, 52.39) == [(28.45, True), (52.39, False)]
    assert await snapshot() == before
    assert await page.read(f"""Array.from({forms}, form =>
        [form.elements.capacity.valueAsNumber, form.elements.record.checked])""") == [[28.45, True], [52.39, False]]


async def unlock(page, client, cfg):
    await page.send("Page.navigate", url=str(client.make_url("/")))
    await page.wait("document.readyState === 'complete' && !!document.querySelector('#admin')")
    await page.layout(320)
    await page.click("#admin")
    await page.send("Input.insertText", text=cfg.admin)
    await page.click("#unlock button")
    await page.wait("!document.querySelector('#dashboard').hidden")
    assert await page.read("document.querySelector('#admin').value === ''")


async def exercise_signin(page, root):
    # Test the real management page and live-mode routes with no cloud connection.
    cfg = replace(settings(root), directory=root / "live", simulation=False)
    provider = Provider()
    with patch("server.runtime.Account", lambda db: Account(db, provider)):
        async with TestClient(TestServer(create_app(cfg, polling=False), host="127.0.0.1")) as client:
            await unlock(page, client, cfg)
            assert await page.read("!document.querySelector('#signin').hidden && document.querySelector('#login').hidden")
            assert await page.read("document.querySelector('#step-account').ariaCurrent === 'step'")
            await page.click("#phone")
            await page.send("Input.insertText", text="10000000000")
            await page.click("#sms button")
            await page.wait("!document.querySelector('#login').hidden && document.activeElement.id === 'code'")
            assert provider.events == ["sms"]
            await page.wait("document.querySelector('#send-sms').disabled && !document.querySelector('#sms-note').hidden")
            await page.send("Input.insertText", text="123456")
            await page.click("#login button")
            await page.wait("document.querySelector('#signin').hidden && document.querySelectorAll('#cars input').length === 1")
            assert provider.events == ["sms", "login", "exchange", "vehicles"]
            assert await page.read("document.querySelector('#step-code').ariaCurrent === 'step'")
            assert await page.read("['phone', 'code'].every(id => !document.getElementById(id).value)")
            await page.layout(390)
            await unlock(page, client, cfg)
            assert await page.read("document.querySelector('#signin').hidden && document.querySelectorAll('#cars input').length === 1")
            assert provider.events.count("sms") == provider.events.count("login") == 1
    print("PASS administrator unlock, SMS form, login, vehicle list and reopening with a fake provider")


async def exercise(page, client, cfg):
    runtime = client.app[_RUNTIME]
    assert runtime.config.simulation and len(runtime.vehicles) == 2
    await unlock(page, client, cfg)
    assert await page.read("document.querySelector('#signin').hidden")
    await page.wait("document.querySelectorAll('#cars input').length === 2")
    assert await page.read("document.querySelector('#step-car').ariaCurrent === 'step' && document.querySelector('#scopes').hidden")
    await page.layout(320)
    await exercise_capacity(page, runtime)
    # Both writes complete even if the second is issued before the first response.
    await page.read("document.querySelectorAll('#vehicles input[role=switch]').forEach(el => el.click())")
    await page.wait("Array.from(document.querySelectorAll('#vehicles input[role=switch]'), el => el.defaultChecked).join() === 'false,true'")
    assert [entry["record"] for entry in runtime.db.read("vehicles").values()].count(True) == 1
    for number in (1, 2):
        await page.click(f"#cars label:nth-of-type({number}) input")

    assert await page.read("document.querySelector('#step-code').ariaCurrent === 'step'")
    async def pair(history=False, restricted=False):
        await page.click("#make-code")
        await page.wait("!document.querySelector('#ticket').hidden")
        if not runtime.db.devices():
            assert await page.read("document.querySelector('#step-phone').ariaCurrent === 'step'")
            assert await page.read("document.querySelector('#phone-path').textContent.includes('Docker')")
            code = await page.read("document.querySelector('#invitation').value")
            await page.click("#diagnose")
            await page.wait("!document.querySelector('#diagnose').disabled")
            assert code and code == await page.read("document.querySelector('#invitation').value")
            await page.click("#check-device")
            await page.wait("!document.querySelector('#device-result').hidden")
            assert await page.read("!document.querySelector('#ticket').hidden")
        body = {"code": await page.read("document.querySelector('#invitation').value"),
                "device_id": str(uuid4()), "label": "同名手机"}
        if restricted:
            rejected = await client.post("/api/v1/pair", json=body)
            assert rejected.status == 403
        if history:
            body["purpose"] = "history"
        reply = await client.post("/api/v1/pair", json=body)
        assert reply.status == 200
        return (await reply.json())["result"]

    async def controls(device, *, location=(True, True), media=(True, True)):
        reply = await client.post("/api/v1/vehicles", json={}, headers={"Authorization": "Bearer " + device["token"]})
        assert reply.status == 200
        cars = (await reply.json())["result"]
        assert len(cars) == 2
        assert tuple(car["grants"]["location"] for car in cars) == location
        assert tuple(car["backendAccess"]["media"] for car in cars) == media
        return [car["grants"]["control"] for car in cars]

    assert await page.read("document.querySelectorAll('#scopes input[value]:enabled:checked').length === 6")
    full = await pair()
    await page.click("#check-device")
    await page.wait("document.querySelector('#setup').hidden && !document.querySelector('#overview').hidden")
    assert await page.read("document.querySelector('#ticket').hidden && !document.querySelector('#invitation').value")
    assert await controls(full) == [True, True]
    assert all("bluetooth_key" not in grant and "bluetooth" in grant
               for grant in runtime.db.devices()[0]["grants"].values())
    records = await pair(history=True)
    assert await controls(records, location=(False, False), media=(False, False)) == [False, False]
    await page.click('#scopes input[value="control"]')
    assert await page.read("document.querySelector('#bluetooth-key').matches(':disabled:not(:checked)')")
    readonly = await pair()
    assert await controls(readonly) == [False, False]
    await page.click('#scopes input[value="control"]')
    assert await page.read("!document.querySelector('#bluetooth-key').checked")
    await page.click("#history-purpose")
    assert await page.read("document.querySelector('#scopes input[value=control]').parentElement.hidden")
    await page.click("#full-purpose")
    assert await page.read("!document.querySelector('#scopes input[value=control]').parentElement.hidden")
    await page.click("#history-purpose")
    assert await page.read("""document.querySelector('#scopes input[value="control"]').disabled &&
        !document.querySelector('#scopes input[value="location"]').checked""")
    await page.click('#scopes input[value="location"]')
    history = await pair(history=True, restricted=True)
    assert await controls(history, media=(False, False)) == [False, False]
    await page.click("#refresh")
    await page.wait("document.querySelectorAll('#devices .device-access button').length === 12")
    for width in (320, 390, 768, 1100, 320):
        await page.layout(width)
    device = '#devices button[aria-label*="' + readonly["device_id"][-6:] + '"][aria-label*="尾号 0001"]'
    target = device + '[data-scope="control"]'
    await page.click(target, confirm=False)
    assert await controls(readonly) == [False, False]
    await page.click(target, confirm=True)
    await page.wait(f"document.querySelector('{target}').textContent === '收回控车'")
    assert await controls(readonly) == [True, False] and await controls(full) == [True, True]
    await page.click(target, confirm=True)
    await page.wait(f"document.querySelector('{target}').textContent === '开启控车'")
    assert await controls(readonly) == [False, False] and await controls(history, media=(False, False)) == [False, False]
    for scope, name in (("location", "位置"), ("media", "媒体")):
        toggle = device + '[data-scope="' + scope + '"]'
        await page.click(toggle, confirm=False)
        assert await controls(readonly) == [False, False]
        await page.click(toggle, confirm=True)
        await page.wait(f"document.querySelector('{toggle}').textContent === '开启{name}'")
        assert await controls(readonly, **{scope: (False, True)}) == [False, False]
        assert await controls(full) == [True, True]
        await page.click(toggle, confirm=True)
        await page.wait(f"document.querySelector('{toggle}').textContent === '收回{name}'")
        assert await controls(readonly) == [False, False]
    assert await page.read("document.querySelector('#history-purpose').checked")
    cars = runtime.account.client.vehicles
    cars[0] = replace(cars[0], raw={**cars[0].raw, "rightList": ""})
    await page.click("#refresh")
    await page.wait(f"document.querySelector('{target}').disabled")
    assert await controls(full) == [False, True] and not runtime.account.client.sent
    await page.click("#lock")
    assert await page.read("document.querySelector('#dashboard').hidden && "
                           "!document.querySelector('#devices').children.length")


async def main():
    with TemporaryDirectory(prefix="leapmore-admin-") as path:
        root = Path(path)
        cfg = settings(root)
        async with browser(root) as page:
            async with asyncio.timeout(75):
                await exercise_signin(page, root)
                async with TestClient(TestServer(create_app(cfg, polling=False), host="127.0.0.1")) as client:
                    await exercise(page, client, cfg)
    print("PASS admin UI at 320/390/768/1100 px, 4 phones, 2 cars, decimal capacity without recorder changes, "
          "no vehicle commands")


if __name__ == "__main__":
    asyncio.run(main())
