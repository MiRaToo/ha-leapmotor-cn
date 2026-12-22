// #12. 构建后执行 CHROME_BIN=/path/to/chromium node tools/control-charge-layout.mjs。
// 离线加载实际发布的卡片，用浏览器测量几何位置。无需运行 HA，临时配置用完即删。
import { spawnSync } from "node:child_process";
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { pathToFileURL } from "node:url";

async function checkLayout() {
  const failures = [];
  const measurements = [];
  const widths = [320, 260, 288, 340, 352, 360, 384, 412, 560, 768];
  // 预留 HA 图标的真实宽度。
  customElements.define("ha-icon", class extends HTMLElement {
    connectedCallback() {
      this.style.width = this.style.height = "var(--mdc-icon-size)";
    }
  });
  const cases = [
    { name: "C10 AC", reev: true, minutes: 215 },
    { name: "C10 DC", reev: true, minutes: 719, dc: true, pending: true },
    { name: "BEV", minutes: 35 },
    { name: "driving", reev: true, driving: true },
    { name: "parked", reev: true, parked: true },
  ];
  for (const { name, reev, minutes, dc, pending, driving, parked } of cases) {
    const states = {};
    const entities = {};
    function sensor(key, value, attributes = {}) {
      const id = entities[key] = "sensor.test_" + key;
      states[id] = { entity_id: id, state: String(value), attributes };
    }
    sensor("battery", dc ? 100 : 65, { charging_voltage: 500, charging_current: dc ? -251 : -5 });
    sensor("vehicle_state", driving ? "driving" : "parked", {
      speed: 110, pending_commands: pending ? ["windows"] : [],
      unconfirmed_commands: pending ? ["lock"] : [],
    });
    sensor("charging_state", minutes ? "charging" : "unplugged", {
      remaining_minutes: minutes, dc_connected: !!dc,
    });
    sensor("range", 294, { reev: !!reev });
    if (reev) {
      sensor("fuel_range", dc ? 838 : 98);
      sensor("fuel_level", dc ? 96 : 9);
      sensor("total_range", dc ? 1132 : 392);
    }
    const cards = widths.map(width => {
      const card = document.createElement("leapmotor-control");
      card.setConfig({ type: "custom:leapmotor-control", name: dc ? "零跑 C10 增程版" : "零跑 C10", entities, show: ["hero"] });
      card.style.width = width + "px";
      document.body.appendChild(card);
      card.hass = { states, themes: { darkMode: !!dc }, callWS: async () => [] };
      return card;
    });
    await new Promise(resolve => setTimeout(resolve, 80));
    for (const [index, card] of cards.entries()) {
      const width = widths[index];
      const root = card.shadowRoot;
      const rect = el => el.getBoundingClientRect();
      const all = selector => Array.from(root.querySelectorAll(selector));
      const pills = all(".heroRight .pill");
      const bars = all(".powerMeterRow .bar");
      const values = all(".rn, .liveBig");
      if (pills.length !== (pending ? 4 : 2) || bars.length !== (reev ? 2 : 1) ||
          values.length !== (parked ? 1 : 2) || (minutes && !root.querySelector(".pill.chg")?.textContent.includes("剩")) ||
          (!parked && root.querySelector(".liveBig b")?.textContent !== (driving ? "110" : dc ? "125.5" : "2.5"))) {
        throw Error(name + ": incomplete test data");
      }
      const hero = rect(root.querySelector(".p-hero"));
      const tracks = bars.map(rect);
      const overflow = Math.max(...tracks.map(t => t.right)) - hero.right;
      const gap = tracks[0].top - Math.max(...pills.map(p => rect(p).bottom));
      const assert = (test, msg) => { if (!test) failures.push(name + " " + width + ": " + msg); };
      if (width === 320) measurements.push({ name, overflow: Math.max(0, overflow), gap });
      assert(Math.abs(rect(root.querySelector(".card")).width - width) < 1, "card width");
      assert(overflow <= 0.5, "progress overflow " + overflow.toFixed(1) + "px");
      assert(tracks.every(t => t.width > 0 && Math.abs(t.left - tracks[0].left) < 0.5 &&
        Math.abs(t.right - tracks[0].right) < 0.5), "misaligned tracks");
      if (!parked) assert(gap >= 4, "insufficient clearance " + gap.toFixed(1) + "px");
      const items = [...pills, ...values, ...bars, ...all(".vnameRow, .powerMeterLabel")];
      for (const [i, el] of items.entries()) {
        const a = rect(el);
        assert(a.width > 0 && a.height > 0 && a.left >= hero.left - 0.5 && a.right <= hero.right + 0.5,
          el.className + " outside hero");
        // 驻车时单独的续航文字是行内元素，字形框可高于行框。只检查它的宽度和上面的胶囊。
        if (parked && el === values[0]) continue;
        assert(a.top >= hero.top - 0.5 && a.bottom <= hero.bottom + 0.5, el.className + " outside hero");
        assert(el.scrollWidth <= el.clientWidth + 1, el.className + " clipped");
        for (const other of items.slice(i + 1)) {
          const b = rect(other);
          assert(Math.min(a.right, b.right) <= Math.max(a.left, b.left) + 0.5 ||
            Math.min(a.bottom, b.bottom) <= Math.max(a.top, b.top) + 0.5,
          el.className + " overlaps " + other.className);
        }
      }
      card.remove();
    }
  }
  return { checked: cases.length * widths.length, measurements, failures };
}

const chrome = process.env.CHROME_BIN || [
  "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
  "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
  "/usr/bin/chromium", "/usr/bin/google-chrome",
].find(existsSync);
if (!chrome) throw Error("Set CHROME_BIN to a local Chrome, Chromium or Edge executable.");
const bundle = readFileSync(new URL("../custom_components/leapmotor/www/leapmotor-control.js", import.meta.url), "utf8");
const tmp = mkdtempSync(join(tmpdir(), "leapmotor-charge-"));
try {
  const html = join(tmp, "index.html");
  writeFileSync(html, `<!doctype html><meta charset="utf-8">
    <meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:">
    <style>body { margin:0; font:14px sans-serif }</style><body><pre id="report"></pre>
    <script type="module">${bundle.replace(/<\/script/gi, "<\\/script")}</script>
    <script type="module">
      // --dump-dom 快进虚拟时间时不等动画帧。
      window.requestAnimationFrame = cb => setTimeout(() => cb(performance.now()), 16);
      window.cancelAnimationFrame = clearTimeout;
      const report = document.getElementById("report");
      try { report.textContent = JSON.stringify(await (${checkLayout})()); }
      catch (error) { report.textContent = JSON.stringify({ failures: [String(error)] }); }
    </script>`);
  const run = spawnSync(chrome, [
    "--headless", "--no-first-run", "--disable-gpu", "--disable-sync", "--disable-background-networking",
    "--disable-component-update", "--host-resolver-rules=MAP * ~NOTFOUND", "--user-data-dir=" + join(tmp, "profile"),
    "--virtual-time-budget=3000", "--dump-dom", pathToFileURL(html).href,
  ], { encoding: "utf8", timeout: 30000, maxBuffer: 4 * 1024 * 1024 });
  if (run.error) throw run.error;
  const report = run.stdout.match(/<pre id="report">(.+?)<\/pre>/)?.[1];
  if (run.status !== 0 || !report) throw Error("Chrome layout check failed (" +
    (run.signal || run.status) + "): " + run.stderr.slice(-500));
  const result = JSON.parse(report);
  console.log(result.checked, "layouts; measurements at 320px", result.measurements);
  if (result.failures.length) throw Error(result.failures.slice(0, 10).join("\n"));
} finally {
  rmSync(tmp, { recursive: true, force: true, maxRetries: 3 });
}
