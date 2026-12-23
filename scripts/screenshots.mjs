// Headless screenshots of the local Sonoran (127.0.0.1:18000) -> screenshots/.
// Playwright is only loaded as a library from PLAYWRIGHT_LIB (a path), nothing is installed here.
// No basemap tiles are fetched (MAP_TILE_URL is empty by design), so maps show nodes on a plain background.
import { createRequire } from "node:module";
import { mkdirSync } from "node:fs";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";

const require = createRequire(import.meta.url);
const { chromium } = require(process.env.PLAYWRIGHT_LIB);
const OUT = join(dirname(fileURLToPath(import.meta.url)), "..", "screenshots");
const BASE = process.env.SONORAN_URL ?? "http://127.0.0.1:18000/";
mkdirSync(OUT, { recursive: true });

const pages = [
  ["01-dashboard", "#dashboard"],
  ["02-nodes", "#nodes"],
  ["03-map", "#map"],
  ["04-stats", "#stats"],
  ["05-chat-hidden", "#chat"],
];

const browser = await chromium.launch({ headless: true });
const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 1 });
// Belt and braces: block anything that is not the local Sonoran.
await ctx.route("**/*", (r) => (r.request().url().startsWith(BASE) ? r.continue() : r.abort()));
const page = await ctx.newPage();
const errors = [];
page.on("pageerror", (e) => errors.push(String(e)));
for (const [name, hash] of pages) {
  await page.goto(BASE + hash, { waitUntil: "networkidle" });
  await page.waitForTimeout(2500);
  await page.screenshot({ path: join(OUT, `${name}.png`) });
  console.log(`screenshot ${name}.png`);
  if (hash === "#map") {
    // Zoom in on the cluster: 19-bit cells (~90 x 65 m) become visible as a grid of positions.
    for (let i = 0; i < 4; i++) { await page.locator(".leaflet-control-zoom-in").first().click(); await page.waitForTimeout(600); }
    await page.waitForTimeout(1500);
    await page.screenshot({ path: join(OUT, "03b-map-zoomed.png") });
    console.log("screenshot 03b-map-zoomed.png");
  }
}
await browser.close();
if (errors.length) console.log("page errors:", errors.slice(0, 5));
