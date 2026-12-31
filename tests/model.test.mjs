// Tests for Model.js. The QML library is loaded by stripping .pragma library.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const source = readFileSync(join(dirname(fileURLToPath(import.meta.url)), "..", "Model.js"), "utf8")
  .replace(".pragma library", "");
const M = {};
new Function("exports", source + `
Object.assign(exports, {
  normalizeSettings, defaultUnitForLocale, nextRefresh, nextAlertMinutes, ALERT_SOUNDS, ALERT_SOUND_EVENTS, alertSoundEvent,
  sanitizeText, normalizeErrorCode, normalizeSnapshot, parseSnapshot,
  parseResult, toDisplay, formatGlucose, formatDisplayValue, trendGlyph, trendKey,
  glucoseStatus, ageInfo, freshnessInfo, parseAlertState, evaluateAlert, buildAlertNotification, niceStep, buildGraph, sensorInfo,
});`)(M);

const NOW = 1_800_000_000_000;

function snapshot(overrides = {}) {
  return {
    ok: true,
    fetchedAt: Math.floor(NOW / 1000),
    sessionId: "a".repeat(32),
    patient: { name: "Anna Test", patientId: "patient-a" },
    current: { mgdl: 112.4, trendArrow: 3, timestamp: Math.floor(NOW / 1000) - 60, isHigh: false, isLow: false },
    targetLowMgdl: 70,
    targetHighMgdl: 180,
    graph: [
      { t: Math.floor(NOW / 1000) - 3600, mgdl: 90 },
      { t: Math.floor(NOW / 1000) - 1800, mgdl: 105 },
      { t: Math.floor(NOW / 1000) - 60, mgdl: 112.4 },
    ],
    ...overrides,
  };
}

test("settings normalize and refresh cycles", () => {
  assert.deepEqual(M.normalizeSettings({}), { refreshMinutes: 5, unit: "mmol", rangeHours: 12, alerts: true, alertMinutes: 5, alertSound: "warning", lluVersion: "4.16.0" });
  assert.deepEqual(M.normalizeSettings({ refreshMinutes: 999, unit: "mgdl", rangeHours: 6, alerts: false, alertMinutes: 10, lluVersion: "4.16.0" }), { refreshMinutes: 5, unit: "mgdl", rangeHours: 6, alerts: false, alertMinutes: 10, alertSound: "warning", lluVersion: "4.16.0" });
  assert.deepEqual(M.normalizeSettings({ refreshMinutes: -5, unit: "bad", rangeHours: 7, alertMinutes: 30 }), { refreshMinutes: 5, unit: "mmol", rangeHours: 12, alerts: true, alertMinutes: 5, alertSound: "warning", lluVersion: "4.16.0" });
  assert.equal(M.normalizeSettings({ alerts: "off" }).alerts, false);
  assert.equal(M.normalizeSettings({ alerts: "on" }).alerts, true);
  assert.equal(M.normalizeSettings({ alerts: null }).alerts, true);
  assert.equal(M.normalizeSettings({ alertMinutes: 5 }).alertMinutes, 5);
  assert.equal(M.nextAlertMinutes(5), 10);
  assert.equal(M.nextAlertMinutes(10), 15);
  assert.equal(M.nextAlertMinutes(15), 5);
  assert.equal(M.normalizeSettings({ refreshMinutes: "abc" }).refreshMinutes, 5);
  for (const bad of [null, "", "  ", false, true, [], {}, NaN, Infinity])
    assert.equal(M.normalizeSettings({ refreshMinutes: bad }).refreshMinutes, 5, String(bad));
  assert.equal(M.normalizeSettings({ refreshMinutes: "15" }).refreshMinutes, 15);
  assert.equal(M.normalizeSettings({ rangeHours: null }).rangeHours, 12);
  assert.equal(M.normalizeSettings({ rangeHours: "" }).rangeHours, 12);
  assert.equal(M.normalizeSettings({ rangeHours: "6" }).rangeHours, 6);
  assert.equal(M.nextRefresh(5), 10);
  assert.equal(M.nextRefresh(15), 0);
  assert.equal(M.nextRefresh(0), 1);
  assert.equal(M.nextRefresh(1), 5);
  assert.equal(M.nextRefresh(10), 15);
  assert.equal(M.normalizeSettings({ refreshMinutes: 1 }).refreshMinutes, 1);
  assert.equal(M.normalizeSettings({ refreshMinutes: 0 }).refreshMinutes, 0);
});

test("lluVersion setting validates and defaults to 4.16.0", () => {
  assert.equal(M.normalizeSettings({}).lluVersion, "4.16.0");
  assert.equal(M.normalizeSettings({ lluVersion: "4.20.1" }).lluVersion, "4.20.1");
  assert.equal(M.normalizeSettings({ lluVersion: " 4.21.0 " }).lluVersion, "4.21.0");
  for (const bad of ["", "4.2", "v4.16.0", "4.16.0.1", "abc", null, 4160, {}, []])
    assert.equal(M.normalizeSettings({ lluVersion: bad }).lluVersion, "4.16.0", String(bad));
});

test("alert sound settings normalize and stay on warning", () => {
  assert.equal(M.normalizeSettings({ alertSound: "alarm" }).alertSound, "warning");
  assert.equal(M.normalizeSettings({ alertSound: "<bad>" }).alertSound, "warning");
  assert.equal(M.normalizeSettings({ alertSound: null }).alertSound, "warning");
  assert.deepEqual(M.ALERT_SOUNDS, ["warning"]);
  assert.equal(M.alertSoundEvent("warning"), "dialog-warning");
  assert.equal(M.alertSoundEvent("unknown"), "dialog-warning");
});

test("dynamic text is neutralized for PlainText and tooltip sinks", () => {
  const name = M.sanitizeText("<b>Ann</b> & <img src=x onerror=alert(1)>", 80);
  assert.ok(!/[<>&]/.test(name), name);
  assert.equal(name, "‹b›Ann‹/b› ＆ ‹img src=x onerror=alert(1)›");
  assert.equal(M.sanitizeText("Ann\n\tMarie\u0000\u202e"), "Ann Marie");
  assert.equal(M.sanitizeText("x".repeat(200), 80).length, 80);
  assert.equal(M.sanitizeText(null), "");
  assert.equal(M.sanitizeText(42), "");
  const parsed = M.parseResult(JSON.stringify(snapshot({ patient: { name: "<script>alert(1)</script>", patientId: "patient-a" } })));
  assert.ok(parsed.ok);
  assert.ok(!/[<>&]/.test(parsed.patient.name));
  assert.ok(parsed.patient.name.length <= 80);
});

test("sanitizeText truncation never splits a surrogate pair", () => {
  const cut = M.sanitizeText("a".repeat(79) + "😀b", 80);
  assert.equal(cut, "a".repeat(79));
  assert.ok(!/[\uD800-\uDFFF]/.test(cut.slice(-1)));
  const exact = M.sanitizeText("a".repeat(78) + "😀", 80);
  assert.equal(exact, "a".repeat(78) + "😀");
  assert.equal(exact.length, 80);
});

test("parseResult validates payloads and maps error codes", () => {
  const ok = M.parseResult(JSON.stringify(snapshot()));
  assert.ok(ok.ok);
  assert.equal(ok.patient.name, "Anna Test");
  assert.deepEqual(M.parseResult("not json"), { ok: false, errorCode: "invalid_response" });
  assert.deepEqual(M.parseResult(""), { ok: false, errorCode: "invalid_response" });
  assert.deepEqual(M.parseResult("[]"), { ok: false, errorCode: "invalid_response" });
  assert.deepEqual(M.parseResult(JSON.stringify({ ok: false, errorCode: "bad_credentials" })), { ok: false, errorCode: "bad_credentials" });
  assert.deepEqual(M.parseResult(JSON.stringify({ ok: false, errorCode: "busy" })), { ok: false, errorCode: "busy" });
  assert.deepEqual(M.parseResult(JSON.stringify({ ok: false, errorCode: "<b>boom</b>" })), { ok: false, errorCode: "unexpected" });
  assert.deepEqual(M.parseResult(JSON.stringify({ ok: true, current: { mgdl: "112", timestamp: 1 } })), { ok: false, errorCode: "invalid_response" });
  assert.equal(M.parseResult("x".repeat(300000)).ok, false);
});

test("snapshot parsing bounds arrays, timestamps and targets", () => {
  const graph = [];
  for (let i = 0; i < 600; i++) graph.push({ t: 1700000000 + i * 60, mgdl: 100 + i });
  graph.push({ t: "bad", mgdl: 100 }, { t: 1700001000, mgdl: 5000 }, null);
  const parsed = M.parseSnapshot(JSON.stringify(snapshot({
    graph,
    targetLowMgdl: 400,
    targetHighMgdl: 100,
    patient: { name: "A", patientId: "../../etc" },
    current: { mgdl: 112, trendArrow: 99, timestamp: 1700000000, isHigh: false, isLow: false },
  })));
  assert.ok(parsed);
  assert.equal(parsed.graph.length, 400);
  assert.equal(parsed.targetLowMgdl, 70);
  assert.equal(parsed.targetHighMgdl, 180);
  assert.equal(parsed.patient.patientId, "");
  assert.equal(parsed.current.trendArrow, 0);
  assert.equal(parsed.graph[399].mgdl, 699);
  assert.equal(M.parseSnapshot("{}"), null);
  assert.equal(M.parseSnapshot(JSON.stringify(snapshot({ current: { mgdl: 5, timestamp: 1700000000 } }))), null);
});

test("glucose display conversion and localization", () => {
  const comma = (value, decimals) => value.toFixed(decimals).replace(".", ",");
  assert.equal(M.formatGlucose(112.4, "mmol", comma), "6,2");
  assert.equal(M.formatGlucose(112.4, "mgdl", comma), "112");
  assert.equal(M.formatGlucose(100, "mmol"), "5.5");
  assert.equal(M.formatGlucose(100, "mgdl"), "100");
  assert.equal(M.toDisplay(180.182, "mmol"), 180.182 / 18.0182);
  assert.equal(M.formatDisplayValue(2.5, "mmol", comma), "2,5");
  assert.equal(M.formatDisplayValue(5, "mgdl", comma), "5");
});

test("trend, status and age helpers", () => {
  assert.equal(M.trendGlyph(1), "↓");
  assert.equal(M.trendGlyph(5), "↑");
  assert.equal(M.trendGlyph(0), "");
  assert.equal(M.trendKey(4), "trend.rising");
  assert.equal(M.trendKey(0), "");
  assert.equal(M.glucoseStatus(60, 70, 180), "low");
  assert.equal(M.glucoseStatus(70, 70, 180), "inRange");
  assert.equal(M.glucoseStatus(180, 70, 180), "inRange");
  assert.equal(M.glucoseStatus(181, 70, 180), "high");
  assert.deepEqual(M.ageInfo(1000, 1000 * 1000 + 30 * 1000), { unit: "now", count: 0 });
  assert.deepEqual(M.ageInfo(1000, 1000 * 1000 + 5 * 60 * 1000), { unit: "min", count: 5 });
  assert.deepEqual(M.ageInfo(1000, 1000 * 1000 + 3 * 3600 * 1000), { unit: "hour", count: 3 });
  assert.deepEqual(M.ageInfo(1000, 1000 * 1000 + 48 * 3600 * 1000), { unit: "day", count: 2 });
  assert.equal(M.ageInfo(NaN, NOW), null);
  const ts = Math.floor(NOW / 1000);
  assert.deepEqual(M.freshnessInfo(ts - 60, NOW), { state: "fresh", seconds: 60 });
  assert.equal(M.freshnessInfo(ts - 15 * 60, NOW).state, "fresh");
  assert.equal(M.freshnessInfo(ts - 15 * 60 - 1, NOW).state, "stale");
  assert.equal(M.freshnessInfo(ts - 60 * 60, NOW).state, "stale");
  assert.equal(M.freshnessInfo(ts - 60 * 60 - 1, NOW).state, "offline");
  assert.equal(M.freshnessInfo(ts - 2 * 3600, NOW).state, "offline");
  assert.equal(M.freshnessInfo(NaN, NOW), null);
});

test("evaluateAlert throttles out-of-range notifications", () => {
  const nowSec = Math.floor(NOW / 1000);
  const base = M.normalizeSettings({ alerts: true, alertMinutes: 15, lluVersion: "4.16.0" });
  const high = (ts, mgdl = 250) => snapshot({ current: { mgdl, trendArrow: 4, timestamp: ts, isHigh: true, isLow: false } });
  let r = M.evaluateAlert(snapshot(), null, NOW, base);
  assert.equal(r.notify, false);
  assert.equal(r.reason, "in_range");
  r = M.evaluateAlert(high(nowSec - 60), null, NOW, base);
  assert.equal(r.notify, true);
  assert.equal(r.status, "high");
  assert.equal(r.reason, "out_of_range");
  assert.deepEqual(r.state, {
    lastAlertAt: NOW, lastAlertedReadingAt: nowSec - 60, lastStatus: "high",
    lastPatientId: "patient-a", lastSessionId: "a".repeat(32), pending: null, delivery: null
  });
  // Same reading timestamp is never re-notified, even after the cooldown.
  r = M.evaluateAlert(high(nowSec - 60), r.state, NOW + 31 * 60000, base);
  assert.equal(r.notify, false);
  assert.equal(r.reason, "same_reading");
  // A new reading inside the cooldown stays quiet.
  r = M.evaluateAlert(high(nowSec + 4 * 60, 255), r.state, NOW + 5 * 60000, base);
  assert.equal(r.notify, false);
  assert.equal(r.reason, "cooldown");
  // A new reading after the cooldown notifies again.
  r = M.evaluateAlert(high(nowSec + 34 * 60, 260), r.state, NOW + 35 * 60000, base);
  assert.equal(r.notify, true);
  assert.equal(r.state.lastAlertedReadingAt, nowSec + 34 * 60);
  // Stale readings, missing data and disabled alerts stay quiet.
  assert.equal(M.evaluateAlert(high(nowSec - 3600), null, NOW, base).reason, "stale");
  assert.equal(M.evaluateAlert(high(nowSec - 60), null, NOW, M.normalizeSettings({ alerts: false })).reason, "disabled");
  assert.equal(M.evaluateAlert({}, "garbage", NOW, base).reason, "invalid");
  assert.equal(M.evaluateAlert(high(nowSec - 60), null, NaN, base).reason, "invalid");
  const low = snapshot({ current: { mgdl: 55, trendArrow: 2, timestamp: nowSec - 30, isHigh: false, isLow: true } });
  r = M.evaluateAlert(low, null, NOW, base);
  assert.equal(r.notify, true);
  assert.equal(r.status, "low");
  const empty = { lastAlertAt: 0, lastAlertedReadingAt: 0, lastStatus: "", lastPatientId: "", lastSessionId: "", pending: null, delivery: null };
  assert.deepEqual(M.parseAlertState("bad"), empty);
  assert.deepEqual(M.parseAlertState(JSON.stringify({ lastAlertAt: -5, lastAlertedReadingAt: 1e99, lastStatus: "x" })), empty);
  assert.deepEqual(M.parseAlertState(JSON.stringify({ lastAlertAt: 1000, lastAlertedReadingAt: 500, lastStatus: "low" })), {
    lastAlertAt: 1000, lastAlertedReadingAt: 500, lastStatus: "low",
    lastPatientId: "", lastSessionId: "", pending: null, delivery: null
  });
});

test("alert state tracks pending claims and delivery failures per account session", () => {
  const nowSec = Math.floor(NOW / 1000);
  const cfg = M.normalizeSettings({ alerts: true, alertMinutes: 5, lluVersion: "4.16.0" });
  const sessionA = "a".repeat(32);
  const sessionB = "b".repeat(32);
  const high = (ts, sessionId = sessionA, patientId = "patient-a") => snapshot({
    sessionId,
    patient: { name: "Anna Test", patientId },
    current: { mgdl: 250, trendArrow: 4, timestamp: ts, isHigh: true, isLow: false },
  });
  const pending = {
    token: "1".repeat(32), createdAt: NOW, expiresAt: NOW + 60000,
    readingTimestamp: nowSec - 30, status: "high", sessionId: sessionA, patientId: "patient-a",
    next: { lastAlertAt: NOW, lastAlertedReadingAt: nowSec - 30, lastStatus: "high", lastPatientId: "patient-a", lastSessionId: sessionA }
  };
  const delivery = {
    status: "failed", at: NOW + 1000, exitCode: 1, sessionId: sessionA,
    patientId: "patient-a", readingTimestamp: nowSec - 30, alertStatus: "high"
  };
  let r = M.evaluateAlert(high(nowSec - 30), { lastAlertAt: 0, pending }, NOW + 30000, cfg);
  assert.equal(r.notify, false);
  assert.equal(r.reason, "pending");
  assert.deepEqual(r.state.pending, pending);
  // An expired lease may be reclaimed (the helper clears it on claim).
  r = M.evaluateAlert(high(nowSec - 30), { lastAlertAt: 0, pending }, NOW + 60000, cfg);
  assert.equal(r.notify, true);
  r = M.evaluateAlert(high(nowSec - 30), { delivery }, NOW + 30000, cfg);
  assert.equal(r.notify, false);
  assert.equal(r.reason, "delivery_failed");
  // A new reading may try delivery again after a failed notification.
  r = M.evaluateAlert(high(nowSec - 20), { delivery }, NOW + 30000, cfg);
  assert.equal(r.notify, true);
  // Confirmed delivery blocks only via its cooldown, not as a failure.
  r = M.evaluateAlert(high(nowSec - 30), {
    lastAlertAt: NOW, lastAlertedReadingAt: nowSec - 30, lastStatus: "high",
    lastPatientId: "patient-a", lastSessionId: sessionA,
    delivery: { ...delivery, status: "delivered", exitCode: 0 }
  }, NOW + 30000, cfg);
  assert.equal(r.notify, false);
  assert.equal(r.reason, "same_reading");
  // A new account session resets the old cooldown and failure record.
  r = M.evaluateAlert(high(nowSec - 30, sessionB), {
    lastAlertAt: NOW, lastAlertedReadingAt: nowSec - 30, lastStatus: "high",
    lastPatientId: "patient-a", lastSessionId: sessionA, delivery
  }, NOW + 30000, cfg);
  assert.equal(r.notify, true);
  assert.equal(r.state.lastSessionId, sessionB);
  assert.equal(r.state.delivery, null);
  // Malformed pending/delivery records are discarded independently.
  const parsed = M.parseAlertState(JSON.stringify({
    lastAlertAt: 1000, lastAlertedReadingAt: 500, lastStatus: "low",
    pending: { ...pending, token: "bad" }, delivery: { ...delivery, exitCode: true }
  }));
  assert.equal(parsed.pending, null);
  assert.equal(parsed.delivery, null);
  assert.equal(parsed.lastAlertAt, 1000);
});

test("snapshot normalizes the public and cache session id forms", () => {
  assert.equal(M.normalizeSnapshot(snapshot()).sessionId, "a".repeat(32));
  assert.equal(M.normalizeSnapshot(snapshot({ sessionId: undefined, _sessionId: "c".repeat(32) })).sessionId, "c".repeat(32));
  assert.equal(M.normalizeSnapshot(snapshot({ sessionId: "bad" })).sessionId, "");
  assert.equal(M.normalizeSnapshot(snapshot({ sessionId: "a".repeat(32), _sessionId: "c".repeat(32) })).sessionId, "a".repeat(32));
});

test("notification sink text is localized, bounded and markup-free", () => {
  const nowSec = Math.floor(NOW / 1000);
  const comma = (value, decimals) => value.toFixed(decimals).replace(".", ",");
  const snap = snapshot({ current: { mgdl: 250, trendArrow: 4, timestamp: nowSec - 60, isHigh: true, isLow: false } });
  const ru = {
    "unit.mmol": "ммоль/л",
    "notify.titleHigh": "Высокий уровень сахара",
    "notify.body": "Сахар %1 %2%3. Цель %4–%5 %2."
  };
  const n = M.buildAlertNotification(snap, "mmol", comma, (k) => ru[k] || k);
  assert.equal(n.status, "high");
  assert.equal(n.title, "Высокий уровень сахара");
  assert.equal(n.body, "Сахар 13,9 ммоль/л ↗. Цель 3,9–10,0 ммоль/л.");
  const low = snapshot({ current: { mgdl: 55, trendArrow: 1, timestamp: nowSec - 60, isHigh: false, isLow: true } });
  const evil = (k) => k === "notify.titleLow" ? "<b>Low</b>" : (k === "unit.mmol" ? "<script>" : "x %1 %2%3 %4 %5");
  const bad = M.buildAlertNotification(low, "mmol", comma, evil);
  assert.ok(!/[<>&]/.test(bad.title + bad.body));
  assert.ok(bad.title.length <= 120 && bad.body.length <= 300);
  assert.equal(M.buildAlertNotification(snapshot(), "mmol", comma, (k) => ru[k] || k), null);
  assert.equal(M.buildAlertNotification(snap, "mmol", comma, null), null);
});

test("nice step picks readable intervals", () => {
  assert.equal(M.niceStep(10, 4), 2.5);
  assert.equal(M.niceStep(100, 4), 25);
  assert.equal(M.niceStep(0, 4), 1);
});

test("buildGraph filters to the window and maps values into the plot", () => {
  const nowSec = Math.floor(NOW / 1000);
  const snap = snapshot({
    graph: [
      { t: nowSec - 25 * 3600, mgdl: 80 },
      { t: nowSec - 11 * 3600, mgdl: 90 },
      { t: nowSec - 6 * 3600, mgdl: 200 },
      { t: nowSec - 3600, mgdl: 100 },
      { t: nowSec - 60, mgdl: 112.4 },
    ],
  });
  const g = M.buildGraph(snap, { nowMs: NOW, rangeHours: 12, unit: "mmol", width: 400, height: 200, padding: { left: 34, right: 10, top: 12, bottom: 22 } });
  assert.equal(g.empty, false);
  assert.equal(g.points.length, 4);
  assert.equal(g.segments.length, 4);
  assert.equal(g.gaps.length, 3);
  assert.ok(g.gaps.every((gap) => gap.x2 > gap.x1));
  assert.ok(g.points.every((p) => p.x >= 34 && p.x <= 390 && p.y >= 12 && p.y <= 178));
  assert.ok(g.points[0].x < g.points[1].x && g.points[1].x < g.points[2].x && g.points[2].x < g.points[3].x);
  assert.ok(g.current);
  assert.equal(g.current.t, nowSec - 60);
  assert.ok(g.band && g.band.yTop < g.band.yBottom);
  assert.ok(g.yMin < g.yMax);
  assert.ok(g.yTicks.length >= 2);
  assert.equal(g.xTicks.length, 3);
  assert.equal(g.xTicks[0].x, 34);
  assert.equal(g.xTicks[2].x, 390);

  const narrow = M.buildGraph(snap, { nowMs: NOW, rangeHours: 3, unit: "mgdl", width: 400, height: 200 });
  assert.equal(narrow.points.length, 2);
  assert.ok(narrow.points[0].x > 34);
});

test("buildGraph handles no data, tiny sizes and out-of-window current value", () => {
  const nowSec = Math.floor(NOW / 1000);
  assert.equal(M.buildGraph(null, { nowMs: NOW, width: 400, height: 200 }).empty, true);
  assert.equal(M.buildGraph(snapshot(), { nowMs: NOW, width: 20, height: 20 }).empty, true);
  const oldSnap = snapshot({
    graph: [{ t: nowSec - 10 * 3600, mgdl: 100 }],
    current: { mgdl: 250, trendArrow: 1, timestamp: nowSec - 30 * 3600, isHigh: true, isLow: false },
  });
  const g = M.buildGraph(oldSnap, { nowMs: NOW, rangeHours: 6, unit: "mmol", width: 400, height: 200 });
  assert.equal(g.empty, true);
  const g2 = M.buildGraph(oldSnap, { nowMs: NOW, rangeHours: 24, unit: "mgdl", width: 400, height: 200 });
  assert.equal(g2.empty, false);
  assert.equal(g2.current, null);
  assert.equal(g2.points.length, 1);
  assert.ok(g2.yMax >= 180);
});

test("buildGraph appends the current measurement when graph is missing it", () => {
  const nowSec = Math.floor(NOW / 1000);
  const snap = snapshot({
    graph: [{ t: nowSec - 4 * 3600, mgdl: 100 }],
    current: { mgdl: 120, trendArrow: 4, timestamp: nowSec - 30, isHigh: false, isLow: false },
  });
  const g = M.buildGraph(snap, { nowMs: NOW, rangeHours: 6, unit: "mmol", width: 420, height: 220 });
  assert.equal(g.points.length, 2);
  assert.equal(g.points[1].mgdl, 120);
  assert.ok(g.current.x > g.points[0].x);
  assert.equal(g.segments.length, 2);
  assert.equal(g.gaps.length, 1);
  assert.equal(g.gaps[0].x1, g.points[0].x);
  assert.equal(g.gaps[0].x2, g.points[1].x);
});

test("buildGraph keeps dense samples in one segment without false gaps", () => {
  const nowSec = Math.floor(NOW / 1000);
  const graph = [];
  for (let i = 0; i < 6; i++) graph.push({ t: nowSec - i * 5 * 60, mgdl: 100 + i });
  const g = M.buildGraph(snapshot({ graph }), { nowMs: NOW, rangeHours: 3, unit: "mmol", width: 400, height: 200 });
  assert.equal(g.points.length, 6);
  assert.equal(g.segments.length, 1);
  assert.equal(g.segments[0].length, 6);
  assert.equal(g.gaps.length, 0);
});

test("buildGraph accepts 15-minute cadence with jitter and splits missed samples", () => {
  const nowSec = Math.floor(NOW / 1000);
  const graph = [];
  for (let i = 0; i < 5; i++)
    graph.push({ t: nowSec - i * 15.08 * 60, mgdl: 100 + i });
  const g = M.buildGraph(snapshot({ graph }), { nowMs: NOW, rangeHours: 6, unit: "mmol", width: 400, height: 200 });
  assert.equal(g.segments.length, 1);
  assert.equal(g.segments[0].length, 5);
  assert.equal(g.gaps.length, 0);

  const withGap = graph.slice();
  withGap.push({ t: nowSec - 5 * 15.08 * 60 - 31 * 60, mgdl: 110 });
  const g2 = M.buildGraph(snapshot({ graph: withGap }), { nowMs: NOW, rangeHours: 6, unit: "mmol", width: 400, height: 200 });
  assert.equal(g2.segments.length, 2);
  assert.equal(g2.gaps.length, 1);
});

test("evaluateAlert covers cooldown boundaries, old readings, clock jumps and patient switches", () => {
  const nowSec = Math.floor(NOW / 1000);
  const cfg = M.normalizeSettings({ alerts: true, alertMinutes: 5, lluVersion: "4.16.0" });
  const high = (ts, mgdl = 250, patientId = "patient-a") => snapshot({
    patient: { name: "Anna Test", patientId },
    current: { mgdl, trendArrow: 4, timestamp: ts, isHigh: true, isLow: false },
  });
  let r = M.evaluateAlert(high(nowSec - 60), null, NOW, cfg);
  assert.equal(r.notify, true);
  assert.equal(M.evaluateAlert(high(nowSec - 60), r.state, NOW + 299999, cfg).reason, "same_reading");
  // A new reading just inside, exactly at and just past the 5 minute boundary.
  assert.equal(M.evaluateAlert(high(nowSec - 30), r.state, NOW + 299999, cfg).reason, "cooldown");
  assert.equal(M.evaluateAlert(high(nowSec - 30), r.state, NOW + 300000, cfg).notify, true);
  assert.equal(M.evaluateAlert(high(nowSec - 30), r.state, NOW + 300001, cfg).notify, true);
  // A -> B -> A and an older reading after a newer alert never re-notify.
  const b = M.evaluateAlert(high(nowSec - 30), r.state, NOW + 300000, cfg);
  assert.equal(b.notify, true);
  assert.equal(M.evaluateAlert(high(nowSec - 60), b.state, NOW + 900000, cfg).reason, "older_reading");
  // 30 minute freshness boundary.
  assert.equal(M.evaluateAlert(high(nowSec - 1800), null, NOW, cfg).notify, true);
  assert.equal(M.evaluateAlert(high(nowSec - 1801), null, NOW, cfg).reason, "stale");
  // Backwards clock does not reopen the cooldown; future timestamps stay quiet.
  assert.equal(M.evaluateAlert(high(nowSec - 30), r.state, NOW - 60000, cfg).reason, "cooldown");
  assert.equal(M.evaluateAlert(high(nowSec - 30), r.state, NOW - 3600000, cfg).notify, false);
  assert.equal(M.evaluateAlert(high(nowSec + 3600), null, NOW, cfg).reason, "future");
  // Switching patient resets the previous patient's cooldown.
  assert.equal(M.evaluateAlert(high(nowSec - 30, 250, "patient-b"), r.state, NOW + 60000, cfg).notify, true);
  assert.equal(M.evaluateAlert(high(nowSec - 30), r.state, NOW + 300000, cfg).notify, true);
});

// Lifecycle.js pure state-machine decisions used by Panel.qml.
import { readFileSync as readLifecycle } from "node:fs";
const lifecycleSource = readLifecycle(join(dirname(fileURLToPath(import.meta.url)), "..", "Lifecycle.js"), "utf8")
  .replace(".pragma library", "");
const Lifecycle = {};
new Function("exports", lifecycleSource + `
Object.assign(exports, {
  validPid, fetchResultDisposition, pendingRefreshAction, refreshDecision,
  alertStateIsNewer, canNotify, canSendAlert,
  refreshDue, refreshOnOpenDue,
});`)(Lifecycle);

test("lifecycle decisions cover process ordering, timeouts and account changes", () => {
  assert.equal(Lifecycle.validPid(0), false);
  assert.equal(Lifecycle.validPid(null), false);
  assert.equal(Lifecycle.validPid(1234), true);
  // Normal finish: apply; canceled/timed-out: ignore; save/new account: restart.
  assert.equal(Lifecycle.fetchResultDisposition({ loggingOut: false, pendingRefresh: false, epoch: 2, accountEpoch: 2 }), "apply");
  assert.equal(Lifecycle.fetchResultDisposition({ loggingOut: false, pendingRefresh: false, epoch: -1, accountEpoch: 2 }), "ignore");
  assert.equal(Lifecycle.fetchResultDisposition({ loggingOut: false, pendingRefresh: true, epoch: -1, accountEpoch: 3 }), "restart");
  assert.equal(Lifecycle.fetchResultDisposition({ loggingOut: true, pendingRefresh: false, epoch: 2, accountEpoch: 2 }), "ignore");
  // Pending refresh waits for save/running process, clears on logout, starts when idle.
  assert.equal(Lifecycle.pendingRefreshAction({ loggingOut: true, saving: false, pendingRefresh: true, running: false }), "clear");
  assert.equal(Lifecycle.pendingRefreshAction({ loggingOut: false, saving: true, pendingRefresh: true, running: false }), "wait");
  assert.equal(Lifecycle.pendingRefreshAction({ loggingOut: false, saving: false, pendingRefresh: true, running: true }), "wait");
  assert.equal(Lifecycle.pendingRefreshAction({ loggingOut: false, saving: false, saveRunning: true, pendingRefresh: true, running: false }), "wait");
  assert.equal(Lifecycle.pendingRefreshAction({ loggingOut: false, saving: false, logoutRunning: true, pendingRefresh: true, running: false }), "clear");
  assert.equal(Lifecycle.pendingRefreshAction({ loggingOut: false, saving: false, pendingRefresh: true, running: false }), "start");
  assert.equal(Lifecycle.pendingRefreshAction({ loggingOut: false, saving: false, pendingRefresh: false, running: false }), "none");
  // Refresh during save/timeout queues; during active same-account fetch coalesces.
  assert.equal(Lifecycle.refreshDecision({ loggingOut: true, saving: false, running: false, epoch: -1, accountEpoch: 0 }), "ignore");
  assert.equal(Lifecycle.refreshDecision({ loggingOut: false, saving: true, running: false, epoch: -1, accountEpoch: 0 }), "queue");
  assert.equal(Lifecycle.refreshDecision({ loggingOut: false, saving: false, saveRunning: true, running: false, epoch: -1, accountEpoch: 0 }), "queue");
  assert.equal(Lifecycle.refreshDecision({ loggingOut: false, saving: false, logoutRunning: true, running: false, epoch: -1, accountEpoch: 0 }), "ignore");
  assert.equal(Lifecycle.refreshDecision({ loggingOut: false, saving: false, running: true, epoch: -1, accountEpoch: 0 }), "queue");
  assert.equal(Lifecycle.refreshDecision({ loggingOut: false, saving: false, running: true, epoch: 0, accountEpoch: 0 }), "ignore");
  assert.equal(Lifecycle.refreshDecision({ loggingOut: false, saving: false, running: false, epoch: -1, accountEpoch: 0 }), "start");
  // Alert file reloads never roll back a newer claimed cooldown.
  assert.equal(Lifecycle.alertStateIsNewer({ lastAlertAt: 200, lastAlertedReadingAt: 10 }, { lastAlertAt: 100, lastAlertedReadingAt: 10 }), true);
  assert.equal(Lifecycle.alertStateIsNewer({ lastAlertAt: 100, lastAlertedReadingAt: 10 }, { lastAlertAt: 200, lastAlertedReadingAt: 10 }), false);
  assert.equal(Lifecycle.alertStateIsNewer({ lastAlertAt: 100, lastAlertedReadingAt: 10 }, { lastAlertAt: 100, lastAlertedReadingAt: 20 }), false);
  // Pending claim and result updates order by event time and token.
  const pendingA = { lastAlertAt: 0, lastAlertedReadingAt: 0, pending: { token: "a".repeat(32), createdAt: 500, expiresAt: 65000 } };
  const pendingB = { ...pendingA, pending: { token: "b".repeat(32), createdAt: 600, expiresAt: 66000 } };
  const failed = { lastAlertAt: 0, lastAlertedReadingAt: 0, pending: null, delivery: { status: "failed", exitCode: 1, at: 700 } };
  assert.equal(Lifecycle.alertStateIsNewer(pendingA, { lastAlertAt: 0, lastAlertedReadingAt: 0, pending: null }), true);
  assert.equal(Lifecycle.alertStateIsNewer(pendingA, pendingB), false);
  assert.equal(Lifecycle.alertStateIsNewer(pendingB, failed), false);
  assert.equal(Lifecycle.alertStateIsNewer(failed, pendingB), true);
  assert.equal(Lifecycle.alertStateIsNewer({ ...pendingB, pending: null }, pendingB), false);
  assert.equal(Lifecycle.canNotify({ isLeader: true, saving: false, pendingRefresh: false, loggingOut: false, alertStateLoaded: true, hasSnapshot: true }), true);
  assert.equal(Lifecycle.canNotify({ isLeader: false, saving: false, pendingRefresh: false, loggingOut: false, alertStateLoaded: true, hasSnapshot: true }), false);
  assert.equal(Lifecycle.canNotify({ isLeader: true, saving: true, pendingRefresh: false, loggingOut: false, alertStateLoaded: true, hasSnapshot: true }), false);
  const sendState = {
    validAccount: true, saving: false, isLeader: true, alertsEnabled: true,
    hasSnapshot: true, sessionMatches: true, patientMatches: true,
    readingMatches: true, statusMatches: true,
  };
  assert.equal(Lifecycle.canSendAlert(sendState), true);
  assert.equal(Lifecycle.canSendAlert({ ...sendState, alertsEnabled: false }), false);
  assert.equal(Lifecycle.canSendAlert({ ...sendState, validAccount: false }), false);
  assert.equal(Lifecycle.canSendAlert({ ...sendState, saving: true }), false);
  assert.equal(Lifecycle.canSendAlert({ ...sendState, isLeader: false }), false);
  assert.equal(Lifecycle.canSendAlert({ ...sendState, sessionMatches: false }), false);
  assert.equal(Lifecycle.canSendAlert({ ...sendState, statusMatches: false }), false);
});

test("sensor expiry estimates lifetime and warns under three days", () => {
  const baseSec = Math.floor(NOW / 1000);
  const withSensor = (sensor) => M.normalizeSnapshot(snapshot({ sensor }));
  assert.equal(M.normalizeSnapshot(snapshot()).sensor, null);
  assert.equal(M.sensorInfo(snapshot(), NOW), null);
  assert.deepEqual(
    withSensor({ activatedAt: baseSec - 3600, warmupMinutes: 30, productType: 4 }).sensor,
    { activatedAt: baseSec - 3600, warmupMinutes: 30, productType: 4 }
  );
  assert.equal(withSensor({ activatedAt: 1 }).sensor, null);
  assert.equal(withSensor({ activatedAt: baseSec, warmupMinutes: 2000 }).sensor, null);
  assert.equal(withSensor({ activatedAt: baseSec, productType: 101 }).sensor, null);

  // Exactly three days left is not yet "less than three days".
  const threeDaysType4 = withSensor({ activatedAt: baseSec - 12 * 86400, warmupMinutes: 60, productType: 4 });
  const boundary = M.sensorInfo(threeDaysType4, NOW);
  assert.equal(boundary.days, 15);
  assert.equal(boundary.state, "ok");
  assert.equal(boundary.remainingSeconds, 3 * 86400);

  const endingType4 = withSensor({ activatedAt: baseSec - 12 * 86400 - 1, warmupMinutes: 60, productType: 4 });
  const ending = M.sensorInfo(endingType4, NOW);
  assert.equal(ending.state, "ending");
  assert.equal(ending.remainingSeconds, 3 * 86400 - 1);

  const type3 = withSensor({ activatedAt: baseSec - 12 * 86400, warmupMinutes: 60, productType: 3 });
  const endingType3 = M.sensorInfo(type3, NOW);
  assert.equal(endingType3.days, 14);
  assert.equal(endingType3.state, "ending");
  assert.equal(endingType3.remainingSeconds, 2 * 86400);

  const warming = withSensor({ activatedAt: baseSec - 600, warmupMinutes: 60, productType: 3 });
  const warmingInfo = M.sensorInfo(warming, NOW);
  assert.equal(warmingInfo.state, "warming");
  assert.equal(warmingInfo.warmupRemainingSeconds, 3000);

  const expired = withSensor({ activatedAt: baseSec - 20 * 86400, warmupMinutes: 60, productType: 4 });
  const expiredInfo = M.sensorInfo(expired, NOW);
  assert.equal(expiredInfo.state, "expired");
  assert.equal(expiredInfo.remainingSeconds, 0);
});

test("default unit follows the locale until explicitly chosen", () => {
  assert.equal(M.defaultUnitForLocale("en_US"), "mgdl");
  assert.equal(M.defaultUnitForLocale("en-US"), "mgdl");
  assert.equal(M.defaultUnitForLocale("en_GB"), "mmol");
  assert.equal(M.defaultUnitForLocale("de_DE"), "mgdl");
  assert.equal(M.defaultUnitForLocale("fr_FR"), "mgdl");
  assert.equal(M.defaultUnitForLocale("ja_JP"), "mgdl");
  assert.equal(M.defaultUnitForLocale("ru_RU"), "mmol");
  assert.equal(M.defaultUnitForLocale("pt_BR"), "mgdl");
  assert.equal(M.defaultUnitForLocale("pt_PT"), "mgdl");
  assert.equal(M.defaultUnitForLocale("it_IT"), "mgdl");
  assert.equal(M.defaultUnitForLocale("es_ES"), "mgdl");
  assert.equal(M.defaultUnitForLocale("pl_PL"), "mgdl");
  assert.equal(M.defaultUnitForLocale("tr_TR"), "mgdl");
  assert.equal(M.defaultUnitForLocale("id_ID"), "mgdl");
  assert.equal(M.defaultUnitForLocale("fil_PH"), "mgdl");
  assert.equal(M.defaultUnitForLocale("el_GR"), "mgdl");
  assert.equal(M.defaultUnitForLocale("th_TH"), "mgdl");
  assert.equal(M.defaultUnitForLocale("ur_PK"), "mgdl");
  assert.equal(M.defaultUnitForLocale("de_AT"), "mgdl");
  assert.equal(M.defaultUnitForLocale(""), "mmol");
  assert.equal(M.defaultUnitForLocale(undefined), "mmol");
  assert.equal(M.defaultUnitForLocale("en_US.UTF-8"), "mgdl");
  assert.equal(M.normalizeSettings({}, "en_US").unit, "mgdl");
  assert.equal(M.normalizeSettings({}, "en_GB").unit, "mmol");
  assert.equal(M.normalizeSettings({ unit: "auto" }, "en_US").unit, "mgdl");
  assert.equal(M.normalizeSettings({ unit: "bad" }, "de_DE").unit, "mgdl");
  assert.equal(M.normalizeSettings({ unit: "mmol" }, "en_US").unit, "mmol");
  assert.equal(M.normalizeSettings({ unit: "mgdl" }, "ru_RU").unit, "mgdl");
  assert.equal(M.normalizeSettings({}, undefined).unit, "mmol");
});

test("English and Russian translations stay complete and in sync", () => {
  const rootDir = join(dirname(fileURLToPath(import.meta.url)), "..");
  const en = JSON.parse(readFileSync(join(rootDir, "i18n", "en.json"), "utf8"));
  const ru = JSON.parse(readFileSync(join(rootDir, "i18n", "ru.json"), "utf8"));
  const flatten = (value) => {
    if (typeof value === "string") return [value];
    const out = [];
    for (const k of Object.keys(value || {})) out.push(...flatten(value[k]));
    return out;
  };
  assert.deepEqual(Object.keys(en).sort(), Object.keys(ru).sort());
  for (const key of Object.keys(en)) {
    assert.ok(flatten(en[key]).length > 0, "empty English translation: " + key);
    assert.ok(flatten(ru[key]).length > 0, "empty Russian translation: " + key);
    assert.ok(flatten(en[key]).every((v) => v.trim().length > 0), "blank English translation: " + key);
    assert.ok(flatten(ru[key]).every((v) => v.trim().length > 0), "blank Russian translation: " + key);
  }
  assert.ok(!/[\u0400-\u04FF]/.test(JSON.stringify(en)), "English catalog contains Cyrillic");

  const errorCodes = [
    "missing_credentials", "bad_credentials", "rate_limited", "network",
    "auth", "no_connection", "invalid_response", "busy", "unexpected"
  ];
  const formErrors = [
    "invalid_email", "invalid_password", "invalid_region", "invalid_patient_id",
    "invalid_input", "save_failed", "unexpected", "conflict", "busy",
    "bad_credentials", "rate_limited", "network", "auth", "no_connection",
    "invalid_response"
  ];
  const required = [
    ...errorCodes.map((c) => "error." + c),
    ...formErrors.map((c) => "form.error." + c),
    ...["low", "inRange", "high", "noData"].map((s) => "status." + s),
    ...["fallingFast", "falling", "steady", "rising", "risingFast"].map((s) => "trend." + s),
    "unit.mmol", "unit.mgdl",
    "freshness.fresh", "freshness.stale", "freshness.offline",
    "settings.title", "settings.done", "settings.tooltip",
    "settings.section.graph", "settings.section.refresh", "settings.section.units",
    "settings.section.alerts", "settings.section.account",
    "settings.account.change", "settings.account.logout",
    "sensor.expired", "sensor.expiredHint", "sensor.warming",
    "sensor.remaining", "sensor.ending", "age.now",
    "alerts.deliveryFailed", "alerts.sound.warning"
  ];
  for (const key of required) {
    assert.ok(key in en, "missing English key: " + key);
    assert.ok(key in ru, "missing Russian key: " + key);
  }
  for (const key of ["age.min", "age.hour", "age.day", "range.hours"]) {
    assert.ok(en[key] && en[key].one && en[key].other, "English plural incomplete: " + key);
    assert.ok(ru[key] && ru[key].one && ru[key].few && ru[key].many && ru[key].other,
      "Russian plural incomplete: " + key);
  }
  const due = { isLeader: true, refreshMinutes: 5, lastAttemptAt: 1000, nowMs: 1000 + 5 * 60000 + 15000, loggingOut: false, saving: false, loading: false, saveRunning: false, logoutRunning: false };
  assert.equal(Lifecycle.refreshDue(due), true);
  assert.equal(Lifecycle.refreshDue({ ...due, nowMs: due.nowMs - 1 }), false);
  assert.equal(Lifecycle.refreshDue({ ...due, isLeader: false }), false);
  assert.equal(Lifecycle.refreshDue({ ...due, saving: true }), false);
  assert.equal(Lifecycle.refreshDue({ ...due, refreshMinutes: 0 }), false);
  assert.equal(Lifecycle.refreshDue({ ...due, lastAttemptAt: 0 }), false);
  const openState = { refreshMinutes: 5, loggingOut: false, saving: false, loading: false, fetchedAt: 100, lastAttemptAt: 0, nowMs: 100 * 1000 + 60001 };
  assert.equal(Lifecycle.refreshOnOpenDue(openState), true);
  assert.equal(Lifecycle.refreshOnOpenDue({ ...openState, nowMs: openState.nowMs - 1 }), false);
  assert.equal(Lifecycle.refreshOnOpenDue({ ...openState, refreshMinutes: 0 }), false);
  assert.equal(Lifecycle.refreshOnOpenDue({ ...openState, lastAttemptAt: openState.nowMs }), false);
});
