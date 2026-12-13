/**
 * Trading Desk 0.4.2: ISO feed timestamps on Main freshness chips, and the header
 * env badge on initial load. Placeholder data only.
 * Run: node --test trading_desk/tests/test_freshness_badge_042.mjs
 */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const root = dirname(fileURLToPath(import.meta.url));
const main = readFileSync(join(root, "../rootfs/app/static/ui-trial/main.js"), "utf8");
const html = readFileSync(join(root, "../rootfs/app/static/ui-trial/index.html"), "utf8");

function slice(startNeedle, endNeedle) {
  const a = main.indexOf(startNeedle);
  const b = main.indexOf(endNeedle, a);
  assert.ok(a >= 0 && b > a, startNeedle);
  return main.slice(a, b);
}

const fns = new Function(
  slice("function toMs(v)", "function ago(ms)") + "\nreturn { toMs, firstMs };"
)();

test("toMs parses ISO strings with Z, offsets, and microseconds", () => {
  assert.equal(fns.toMs("2026-12-13T04:17:32Z"), Date.parse("2026-12-13T04:17:32Z"));
  assert.equal(fns.toMs("2026-12-12T23:17:32-05:00"), Date.parse("2026-12-12T23:17:32-05:00"));
  assert.equal(fns.toMs("2026-12-13T04:17:32.123456+00:00"), Date.parse("2026-12-13T04:17:32.123Z"));
});

test("toMs keeps numeric ms and accepts numeric strings and epoch seconds", () => {
  const ms = 1797135452343;
  assert.equal(fns.toMs(ms), ms);
  assert.equal(fns.toMs(String(ms)), ms);
  assert.equal(fns.toMs(1797135452), 1797135452000);
});

test("toMs rejects missing or bad values", () => {
  for (const v of [null, undefined, "", "not a date", 0, -5, true, {}, NaN]) assert.equal(fns.toMs(v), null, String(v));
});

test("firstMs skips unusable candidates", () => {
  assert.equal(fns.firstMs(null, undefined, "2026-12-13T04:17:32Z"), Date.parse("2026-12-13T04:17:32Z"));
  assert.equal(fns.firstMs(null, "junk"), null);
});

test("freshness chips read the live ISO fields", () => {
  assert.match(main, /chip\("Schwab", firstMs\(sw\.as_of_ms, sw\.as_of, sw\.ts_ms/);
  assert.match(main, /chip\("Bots feed", firstMs\(d\.updated_ms, d\.updated, d\.ts_ms/);
});

test("header badge is written from the Main tab on load", () => {
  assert.match(html, /id="env" class="badge">…</);
  const badge = slice("function headerBadge()", "function ago(ms)");
  assert.match(badge, /getElementById\("env"\)/);
  assert.match(badge, /S\.env/);
  const render = slice("function render() {", "var p = parts()");
  assert.match(render, /headerBadge\(\);/);
  const tdr = slice("window.TDRenderMain = function (force) {", "if (!S || !mainVisible())");
  assert.match(tdr, /headerBadge\(\);/);
});
