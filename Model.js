.pragma library

// Pure logic for the LibreLink Up widget: snapshot validation, display
// conversion, text neutralization and graph geometry. No Qt, no I/O.

var MGDL_PER_MMOL = 18.0182
var MAX_GRAPH_POINTS = 400
var MAX_GRAPH_INPUT = 2000
var MAX_PAYLOAD_CHARS = 200000
var MAX_NAME_LENGTH = 80
var DEFAULT_LOW_MGDL = 70
var DEFAULT_HIGH_MGDL = 180

var RANGE_OPTIONS = [3, 6, 12, 24]
var REFRESH_OPTIONS = [0, 1, 5, 10, 15]
var ALERT_OPTIONS = [5, 10, 15]
var ALERT_SOUNDS = ["warning"]
var ALERT_SOUND_EVENTS = { warning: "dialog-warning" }
var ALERT_MAX_AGE_SECONDS = 30 * 60
var ALERT_FUTURE_TOLERANCE_SECONDS = 600
var MAX_ALERT_STATE_CHARS = 4096
var ERROR_CODES = [
  "missing_credentials", "bad_credentials", "rate_limited", "network",
  "auth", "no_connection", "invalid_response", "busy", "unexpected"
]
var TREND_GLYPHS = { 1: "↓", 2: "↘", 3: "→", 4: "↗", 5: "↑" }
var TREND_KEYS = {
  1: "trend.fallingFast", 2: "trend.falling", 3: "trend.steady",
  4: "trend.rising", 5: "trend.risingFast"
}

function numberOr(value, fallback) {
  if (typeof value === "number") return isFinite(value) ? value : fallback
  if (typeof value === "string" && value.trim() !== "") {
    var n = Number(value)
    return isFinite(n) ? n : fallback
  }
  return fallback
}

function finiteIn(value, low, high) {
  return typeof value === "number" && isFinite(value) && value >= low && value <= high
}

function boolOr(value, fallback) {
  if (typeof value === "boolean") return value
  if (typeof value === "string") {
    var text = value.trim().toLowerCase()
    if (text === "true" || text === "1" || text === "on") return true
    if (text === "false" || text === "0" || text === "off") return false
  }
  return fallback
}

function roundTo(value, decimals) {
  var factor = Math.pow(10, decimals)
  return Math.round(value * factor) / factor
}

// ---- Settings --------------------------------------------------------------

function normalizeSettings(raw) {
  var src = raw && typeof raw === "object" && !Array.isArray(raw) ? raw : {}
  var refresh = Math.round(numberOr(src.refreshMinutes, 5))
  if (REFRESH_OPTIONS.indexOf(refresh) === -1) refresh = 5
  var unit = src.unit === "mgdl" ? "mgdl" : "mmol"
  var range = numberOr(src.rangeHours, 12)
  if (RANGE_OPTIONS.indexOf(range) === -1) range = 12
  var alerts = boolOr(src.alerts, true)
  var alertMinutes = numberOr(src.alertMinutes, 5)
  if (ALERT_OPTIONS.indexOf(alertMinutes) === -1) alertMinutes = 5
  var alertSound = typeof src.alertSound === "string" && ALERT_SOUNDS.indexOf(src.alertSound) !== -1 ? src.alertSound : "warning"
  var rawVersion = typeof src.lluVersion === "string" ? src.lluVersion.trim() : ""
  var lluVersion = /^\d+\.\d+\.\d+$/.test(rawVersion) ? rawVersion : "4.16.0"
  return {
    refreshMinutes: refresh,
    unit: unit,
    rangeHours: range,
    alerts: alerts,
    alertMinutes: alertMinutes,
    alertSound: alertSound,
    lluVersion: lluVersion
  }
}

function nextRefresh(current) {
  var value = numberOr(current, 5)
  for (var i = 0; i < REFRESH_OPTIONS.length; i++)
    if (REFRESH_OPTIONS[i] > value) return REFRESH_OPTIONS[i]
  return REFRESH_OPTIONS[0]
}

function nextAlertMinutes(current) {
  var value = numberOr(current, 15)
  for (var i = 0; i < ALERT_OPTIONS.length; i++)
    if (ALERT_OPTIONS[i] > value) return ALERT_OPTIONS[i]
  return ALERT_OPTIONS[0]
}

// ---- Safe text -------------------------------------------------------------

// Dynamic text is shown as PlainText, and anything handed to a shared tooltip
// sink is neutralized here first so markup-shaped names can never be parsed.
function sanitizeText(value, maxLength) {
  if (typeof value !== "string") return ""
  var limit = typeof maxLength === "number" && maxLength > 0 ? maxLength : MAX_NAME_LENGTH
  var text = value
    .replace(/[\u0000-\u001f\u007f-\u009f\u200e\u200f\u202a-\u202e\u2066-\u2069]/g, " ")
    .replace(/&/g, "＆")
    .replace(/</g, "‹")
    .replace(/>/g, "›")
    .replace(/\s+/g, " ")
    .trim()
  if (text.length > limit) {
    text = text.slice(0, limit)
    var last = text.charCodeAt(text.length - 1)
    if (last >= 0xd800 && last <= 0xdbff) text = text.slice(0, -1)
  }
  return text
}

// ---- Snapshot parsing ------------------------------------------------------

function normalizeErrorCode(code) {
  return typeof code === "string" && ERROR_CODES.indexOf(code) !== -1 ? code : "unexpected"
}

function normalizeSnapshot(obj) {
  if (!obj || typeof obj !== "object" || Array.isArray(obj) || obj.ok !== true) return null
  var current = obj.current
  if (!current || typeof current !== "object") return null
  if (!finiteIn(current.mgdl, 10, 1000)) return null
  if (!finiteIn(current.timestamp, 1577836800, 4102444800)) return null
  var arrow = finiteIn(current.trendArrow, 1, 5) ? Math.trunc(current.trendArrow) : 0
  var fetchedAt = finiteIn(obj.fetchedAt, 0, 4102444800) ? Math.round(obj.fetchedAt) : 0

  var low = finiteIn(obj.targetLowMgdl, 20, 600) ? obj.targetLowMgdl : DEFAULT_LOW_MGDL
  var high = finiteIn(obj.targetHighMgdl, 20, 600) ? obj.targetHighMgdl : DEFAULT_HIGH_MGDL
  if (low >= high) {
    low = DEFAULT_LOW_MGDL
    high = DEFAULT_HIGH_MGDL
  }

  var patient = obj.patient && typeof obj.patient === "object" ? obj.patient : {}
  var patientId = typeof patient.patientId === "string" && /^[A-Za-z0-9-]{1,64}$/.test(patient.patientId) ? patient.patientId : ""

  var graph = []
  if (Array.isArray(obj.graph)) {
    var limit = Math.min(obj.graph.length, MAX_GRAPH_INPUT)
    for (var i = 0; i < limit; i++) {
      var point = obj.graph[i]
      if (!point || typeof point !== "object") continue
      if (!finiteIn(point.t, 1577836800, 4102444800) || !finiteIn(point.mgdl, 10, 1000)) continue
      graph.push({ t: Math.round(point.t), mgdl: point.mgdl })
    }
  }
  graph.sort(function(a, b) { return a.t - b.t })
  var deduped = []
  for (var j = 0; j < graph.length; j++) {
    if (deduped.length > 0 && deduped[deduped.length - 1].t === graph[j].t) deduped[deduped.length - 1] = graph[j]
    else deduped.push(graph[j])
  }
  if (deduped.length > MAX_GRAPH_POINTS) deduped = deduped.slice(deduped.length - MAX_GRAPH_POINTS)

  return {
    ok: true,
    fetchedAt: fetchedAt,
    patient: {
      name: sanitizeText(patient.name, MAX_NAME_LENGTH),
      patientId: patientId
    },
    current: {
      mgdl: current.mgdl,
      trendArrow: arrow,
      timestamp: Math.round(current.timestamp),
      isHigh: current.isHigh === true,
      isLow: current.isLow === true
    },
    targetLowMgdl: low,
    targetHighMgdl: high,
    graph: deduped
  }
}

function parseSnapshot(raw) {
  var text = typeof raw === "string" ? raw : ""
  if (!text || text.length > MAX_PAYLOAD_CHARS) return null
  try {
    return normalizeSnapshot(JSON.parse(text))
  } catch (e) {
    return null
  }
}

// Parses helper output (fetch) or cache text. Always returns a snapshot with
// ok:true, or {ok:false, errorCode} for UI error handling.
function parseResult(raw) {
  if (raw && typeof raw === "object" && !Array.isArray(raw)) raw = JSON.stringify(raw)
  var text = typeof raw === "string" ? raw : ""
  if (!text || text.length > MAX_PAYLOAD_CHARS) return { ok: false, errorCode: "invalid_response" }
  var parsed
  try {
    parsed = JSON.parse(text)
  } catch (e) {
    return { ok: false, errorCode: "invalid_response" }
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return { ok: false, errorCode: "invalid_response" }
  if (parsed.ok === true) {
    var snapshot = normalizeSnapshot(parsed)
    return snapshot ? snapshot : { ok: false, errorCode: "invalid_response" }
  }
  return { ok: false, errorCode: normalizeErrorCode(parsed.errorCode) }
}

// ---- Glucose display -------------------------------------------------------

function toDisplay(mgdl, unit) {
  return unit === "mgdl" ? mgdl : mgdl / MGDL_PER_MMOL
}

function decimalsFor(unit) {
  return unit === "mgdl" ? 0 : 1
}

function formatNumberWith(formatNumber, value, decimals) {
  if (typeof formatNumber === "function") {
    try { return String(formatNumber(value, decimals)) } catch (e) {}
  }
  return value.toFixed(decimals)
}

function formatGlucose(mgdl, unit, formatNumber) {
  var value = toDisplay(mgdl, unit)
  return formatNumberWith(formatNumber, value, decimalsFor(unit))
}

function formatDisplayValue(value, unit, formatNumber) {
  return formatNumberWith(formatNumber, value, decimalsFor(unit))
}

function trendGlyph(arrow) {
  return TREND_GLYPHS[arrow] || ""
}

function trendKey(arrow) {
  return TREND_KEYS[arrow] || ""
}

function glucoseStatus(mgdl, lowMgdl, highMgdl) {
  if (mgdl < lowMgdl) return "low"
  if (mgdl > highMgdl) return "high"
  return "inRange"
}

function ageInfo(timestamp, nowMs) {
  if (!finiteIn(timestamp, 0, 4102444800) || !finiteIn(nowMs, 0, 1e16)) return null
  var seconds = Math.max(0, Math.floor(nowMs / 1000 - timestamp))
  if (seconds < 60) return { unit: "now", count: 0 }
  if (seconds < 3600) return { unit: "min", count: Math.floor(seconds / 60) }
  if (seconds < 86400) return { unit: "hour", count: Math.floor(seconds / 3600) }
  return { unit: "day", count: Math.floor(seconds / 86400) }
}

// ---- Alerts and notifications ---------------------------------------------

function defaultAlertState() {
  return { lastAlertAt: 0, lastAlertedReadingAt: 0, lastStatus: "", lastPatientId: "" }
}


function alertSoundEvent(sound) {
  return ALERT_SOUND_EVENTS[sound] || ALERT_SOUND_EVENTS.warning
}

function parseAlertState(raw) {
  if (typeof raw === "string") {
    if (!raw || raw.length > MAX_ALERT_STATE_CHARS) return defaultAlertState()
    try { raw = JSON.parse(raw) } catch (e) { return defaultAlertState() }
  }
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return defaultAlertState()
  return {
    lastAlertAt: finiteIn(raw.lastAlertAt, 0, 1e16) ? Math.round(raw.lastAlertAt) : 0,
    lastAlertedReadingAt: finiteIn(raw.lastAlertedReadingAt, 0, 4102444800)
      ? Math.round(raw.lastAlertedReadingAt) : 0,
    lastStatus: raw.lastStatus === "low" || raw.lastStatus === "high" ? raw.lastStatus : "",
    lastPatientId: typeof raw.lastPatientId === "string" && /^[A-Za-z0-9-]{1,64}$/.test(raw.lastPatientId)
      ? raw.lastPatientId : ""
  }
}

// Decides whether an out-of-range reading deserves a notification. It only
// fires for a new reading timestamp, never for a reading older than
// ALERT_MAX_AGE_SECONDS, and at most once per alertMinutes. The caller persists
// the returned state so a shell restart does not reset the cooldown.
function evaluateAlert(snapshot, state, nowMs, settings) {
  var currentState = parseAlertState(state)
  var snap = normalizeSnapshot(snapshot)
  var cfg = normalizeSettings(settings)
  if (!snap || !finiteIn(nowMs, 0, 1e16)) {
    return { notify: false, reason: "invalid", status: "", state: currentState }
  }
  var patientId = snap.patient.patientId || ""
  if (currentState.lastPatientId && currentState.lastPatientId !== patientId) {
    currentState = defaultAlertState()
    currentState.lastPatientId = patientId
  }
  var status = glucoseStatus(snap.current.mgdl, snap.targetLowMgdl, snap.targetHighMgdl)
  if (status === "inRange") {
    return { notify: false, reason: "in_range", status: status, state: currentState }
  }
  if (!cfg.alerts) {
    return { notify: false, reason: "disabled", status: status, state: currentState }
  }
  if (currentState.lastAlertedReadingAt === snap.current.timestamp) {
    return { notify: false, reason: "same_reading", status: status, state: currentState }
  }
  if (snap.current.timestamp < currentState.lastAlertedReadingAt) {
    return { notify: false, reason: "older_reading", status: status, state: currentState }
  }
  var nowSec = Math.floor(nowMs / 1000)
  if (snap.current.timestamp > nowSec + ALERT_FUTURE_TOLERANCE_SECONDS) {
    return { notify: false, reason: "future", status: status, state: currentState }
  }
  if (nowSec - snap.current.timestamp > ALERT_MAX_AGE_SECONDS) {
    return { notify: false, reason: "stale", status: status, state: currentState }
  }
  // A backwards clock jump makes nowMs - lastAlertAt negative; treat it as
  // still inside the cooldown instead of reopening the notification gate.
  if (currentState.lastAlertAt > 0
      && nowMs - currentState.lastAlertAt < cfg.alertMinutes * 60000) {
    return { notify: false, reason: "cooldown", status: status, state: currentState }
  }
  return {
    notify: true,
    reason: "out_of_range",
    status: status,
    state: {
      lastAlertAt: Math.round(nowMs),
      lastAlertedReadingAt: snap.current.timestamp,
      lastStatus: status,
      lastPatientId: patientId
    }
  }
}

function formatTemplate(template, values) {
  return String(template).replace(/%([1-9])/g, function(match, digit) {
    var index = Number(digit) - 1
    return index >= 0 && index < values.length ? String(values[index]) : match
  })
}

// Builds sanitized notify-send title/body text. Translation strings come from
// the shipped catalogs, but everything still passes through sanitizeText so
// the notification sink never receives markup.
function buildAlertNotification(snapshot, unit, formatNumber, translate) {
  var snap = normalizeSnapshot(snapshot)
  if (!snap || typeof translate !== "function") return null
  var status = glucoseStatus(snap.current.mgdl, snap.targetLowMgdl, snap.targetHighMgdl)
  if (status !== "low" && status !== "high") return null
  var displayUnit = unit === "mgdl" ? "mgdl" : "mmol"
  var value = formatGlucose(snap.current.mgdl, displayUnit, formatNumber)
  var low = formatGlucose(snap.targetLowMgdl, displayUnit, formatNumber)
  var high = formatGlucose(snap.targetHighMgdl, displayUnit, formatNumber)
  var unitText = String(translate("unit." + displayUnit) || "")
  var glyph = trendGlyph(snap.current.trendArrow)
  var title = sanitizeText(String(translate(status === "low" ? "notify.titleLow" : "notify.titleHigh") || ""), 120)
  var body = sanitizeText(formatTemplate(String(translate("notify.body") || ""), [
    value, unitText, glyph ? " " + glyph : "", low, high
  ]), 300)
  if (!title || !body) return null
  return { status: status, title: title, body: body }
}

// ---- Graph geometry --------------------------------------------------------

function niceStep(span, targetTicks) {
  if (!(span > 0) || !(targetTicks > 0)) return 1
  var rough = span / targetTicks
  var power = Math.pow(10, Math.floor(Math.log(rough) / Math.LN10))
  var fraction = rough / power
  var nice = fraction <= 1 ? 1 : fraction <= 2 ? 2 : fraction <= 2.5 ? 2.5 : fraction <= 5 ? 5 : 10
  return nice * power
}

function buildGraph(snapshot, options) {
  var opts = options || {}
  var unit = opts.unit === "mgdl" ? "mgdl" : "mmol"
  var rangeHours = RANGE_OPTIONS.indexOf(opts.rangeHours) !== -1 ? opts.rangeHours : 12
  var width = numberOr(opts.width, 0)
  var height = numberOr(opts.height, 0)
  var pad = opts.padding && typeof opts.padding === "object" ? opts.padding : {}
  var left = numberOr(pad.left, 34)
  var right = numberOr(pad.right, 10)
  var top = numberOr(pad.top, 12)
  var bottom = numberOr(pad.bottom, 22)
  var nowMs = numberOr(opts.nowMs, Date.now())
  var windowEnd = Math.floor(nowMs / 1000)
  var windowStart = windowEnd - rangeHours * 3600
  var plotW = Math.max(0, width - left - right)
  var plotH = Math.max(0, height - top - bottom)
  var result = {
    empty: true,
    unit: unit,
    rangeHours: rangeHours,
    windowStart: windowStart,
    windowEnd: windowEnd,
    plot: { x: left, y: top, w: plotW, h: plotH },
    points: [],
    current: null,
    band: null,
    yMin: 0,
    yMax: 0,
    yTicks: [],
    xTicks: []
  }
  if (!snapshot || !snapshot.current || typeof snapshot.graph === "undefined") return result
  if (plotW < 8 || plotH < 8) return result

  var graph = Array.isArray(snapshot.graph) ? snapshot.graph : []
  var inWindow = []
  for (var i = 0; i < graph.length; i++) {
    var p = graph[i]
    if (!p || typeof p !== "object") continue
    if (!finiteIn(p.t, windowStart, windowEnd) || !finiteIn(p.mgdl, 10, 1000)) continue
    inWindow.push({ t: p.t, mgdl: p.mgdl })
  }
  inWindow.sort(function(a, b) { return a.t - b.t })

  var low = finiteIn(snapshot.targetLowMgdl, 20, 600) ? snapshot.targetLowMgdl : DEFAULT_LOW_MGDL
  var high = finiteIn(snapshot.targetHighMgdl, 20, 600) ? snapshot.targetHighMgdl : DEFAULT_HIGH_MGDL
  if (low >= high) { low = DEFAULT_LOW_MGDL; high = DEFAULT_HIGH_MGDL }
  var current = snapshot.current
  var currentInWindow = finiteIn(current.timestamp, windowStart, windowEnd)
  if (currentInWindow) {
    var last = inWindow.length > 0 ? inWindow[inWindow.length - 1] : null
    if (last && last.t === current.timestamp) last.mgdl = current.mgdl
    else if (!last || current.timestamp > last.t) inWindow.push({ t: current.timestamp, mgdl: current.mgdl })
    inWindow.sort(function(a, b) { return a.t - b.t })
  }
  if (inWindow.length === 0 && !currentInWindow) return result
  if (inWindow.length > MAX_GRAPH_POINTS) inWindow = inWindow.slice(inWindow.length - MAX_GRAPH_POINTS)

  var values = [toDisplay(low, unit), toDisplay(high, unit)]
  for (var k = 0; k < inWindow.length; k++) values.push(toDisplay(inWindow[k].mgdl, unit))
  if (currentInWindow) values.push(toDisplay(current.mgdl, unit))
  var valueMin = Math.min.apply(null, values)
  var valueMax = Math.max.apply(null, values)
  var minSpan = unit === "mgdl" ? 20 : 1
  if (valueMax - valueMin < minSpan) {
    var mid = (valueMax + valueMin) / 2
    valueMin = mid - minSpan / 2
    valueMax = mid + minSpan / 2
  }
  var span = valueMax - valueMin
  var step = niceStep(span * 1.16, 4)
  var yMin = Math.max(0, Math.floor((valueMin - span * 0.08) / step) * step)
  var yMax = Math.ceil((valueMax + span * 0.08) / step) * step
  if (!(yMax > yMin)) yMax = yMin + step
  var decimals = unit === "mgdl" ? 0 : 1
  var tickDecimals = Math.max(decimals, Math.min(3, Math.ceil(-Math.log(step) / Math.LN10) + 1))
  yMin = roundTo(yMin, tickDecimals)
  yMax = roundTo(yMax, tickDecimals)

  function yForMgdl(mgdl) {
    var value = toDisplay(mgdl, unit)
    return top + (yMax - value) / (yMax - yMin) * plotH
  }
  function xForTime(t) {
    return left + (t - windowStart) / (windowEnd - windowStart) * plotW
  }

  var points = []
  for (var n = 0; n < inWindow.length; n++) {
    points.push({
      t: inWindow[n].t,
      mgdl: inWindow[n].mgdl,
      x: xForTime(inWindow[n].t),
      y: yForMgdl(inWindow[n].mgdl)
    })
  }
  var yTicks = []
  var tickCount = Math.floor((yMax - yMin) / step + 1e-6)
  for (var tickIndex = 0; tickIndex <= tickCount; tickIndex++) {
    var tickValue = roundTo(yMin + step * tickIndex, tickDecimals)
    yTicks.push({
      value: tickValue,
      y: top + (yMax - tickValue) / (yMax - yMin) * plotH
    })
  }
  var bandTop = Math.max(top, Math.min(top + plotH, yForMgdl(high)))
  var bandBottom = Math.max(top, Math.min(top + plotH, yForMgdl(low)))

  result.empty = false
  result.points = points
  result.current = currentInWindow ? {
    t: current.timestamp,
    mgdl: current.mgdl,
    x: xForTime(current.timestamp),
    y: yForMgdl(current.mgdl)
  } : null
  result.band = bandBottom > bandTop ? { yTop: bandTop, yBottom: bandBottom } : null
  result.yMin = yMin
  result.yMax = yMax
  result.yTicks = yTicks
  result.xTicks = [
    { t: windowStart, x: left },
    { t: windowStart + (windowEnd - windowStart) / 2, x: left + plotW / 2 },
    { t: windowEnd, x: left + plotW }
  ]
  return result
}
