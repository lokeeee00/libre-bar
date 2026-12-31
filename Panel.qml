import QtQuick
import Quickshell
import Quickshell.Io
import qs.Commons as Commons
import qs.Ui
import "Model.js" as Model
import "Lifecycle.js" as Lifecycle

// LibreLink Up bar widget: current glucose, trend and a history graph.
// Network access happens in bin/librelink_up.py; credentials live in
// ~/.config/omarchy/librelink-up.json (mode 0600) and the normalized cache in
// ~/.local/state/omarchy/librelink-up-cache.json so every bar instance and a
// shell restart keep the last reading. Only the primary screen's instance
// refreshes automatically; manual refresh works from any instance.
Panel {
  id: root
  moduleName: "io.github.lokeeee00.librelink"
  ipcTarget: "io.github.lokeeee00.librelink"
  manageIpc: false
  property string fixedEdge: "center"

  readonly property color fg: root.barForeground
  readonly property color dim: Qt.darker(fg, 1.4)
  readonly property color urgent: bar ? bar.urgent : Commons.Color.urgent
  readonly property color accent: Commons.Color.accent
  readonly property string ff: bar ? bar.fontFamily : Commons.Style.font.family
  readonly property bool vertical: bar ? bar.vertical : false
  readonly property real verticalLineHeight: Math.max(Commons.Style.space(18), Math.round(Commons.Style.bar.iconSlot * 0.8))

  readonly property string pluginDir: Quickshell.env("HOME") + "/.config/omarchy/plugins/" + root.moduleName
  readonly property string stateDir: (Quickshell.env("XDG_STATE_HOME") || Quickshell.env("HOME") + "/.local/state") + "/omarchy"
  readonly property string cachePath: root.stateDir + "/librelink-up-cache.json"
  readonly property string alertStatePath: root.stateDir + "/librelink-up-alerts.json"
  readonly property string errorStatePath: root.stateDir + "/librelink-up-error.json"
  readonly property var formatLocale: Qt.locale(Commons.I18n.formatLocale)
  readonly property var regionOptions: ["EU", "RU", "US", "DE", "FR", "JP", "AU", "CA", "LA", "AP", "AE", "EU2", "CN"]

  Commons.Translations {
    id: strings
    directory: Qt.resolvedUrl("i18n")
  }

  // ---- Settings (inline shell.json entry) ---------------------------------
  readonly property var config: Model.normalizeSettings(settings, Commons.I18n.formatLocale)

  function saveSettings(patch) {
    var entry = { id: root.moduleName }
    for (var key in root.settings) if (key !== "id") entry[key] = root.settings[key]
    var hadExplicitUnit = entry.unit === "mmol" || entry.unit === "mgdl"
    var patchHasUnit = !!patch && Object.prototype.hasOwnProperty.call(patch, "unit")
    var merged = Model.normalizeSettings(entry, Commons.I18n.formatLocale)
    for (var k in patch) merged[k] = patch[k]
    merged = Model.normalizeSettings(merged, Commons.I18n.formatLocale)
    for (var m in merged) entry[m] = merged[m]
    if (!hadExplicitUnit && !patchHasUnit) entry.unit = "auto"
    root.settings = entry
    if (root.bar && root.bar.shell && typeof root.bar.shell.updateEntryInline === "function")
      root.bar.shell.updateEntryInline(root.moduleName, entry)
    if (patch && Object.prototype.hasOwnProperty.call(patch, "alerts")
        && patch.alerts === true && root.snapshot) root.maybeNotify(root.snapshot)
  }

  function setSetting(key, value) {
    var patch = {}
    patch[key] = value
    saveSettings(patch)
  }

  // ---- Runtime state -------------------------------------------------------
  property var snapshot: null
  property string errorCode: ""
  property bool loading: false
  property bool hasFetched: false
  property real lastAttemptAt: 0
  property real now: Date.now()
  property var alertState: Model.parseAlertState("")
  property bool alertStateLoaded: false
  property bool alertClaimInFlight: false
  property bool alertDeliveryInFlight: false
  property string alertFailedKey: ""
  property string alertConflictRetryKey: ""
  readonly property bool alertInFlight: root.alertClaimInFlight || root.alertDeliveryInFlight
  property int lastNotifyExit: -1
  property int lastSoundExit: -1
  property bool sharedErrorPresent: false
  property string sharedErrorCode: ""
  property string sharedErrorSessionId: ""
  property string errorSource: ""
  property bool pendingRefresh: false
  property bool refreshScheduled: false
  property int accountInfoSeq: 0
  property bool settingsOpen: false
  readonly property var sensorInfo: root.snapshot
    ? Model.sensorInfo(root.snapshot, root.now) : null

  // In-panel login form. The password only lives here while the user types it
  // and is sent to the helper over stdin, never through process arguments.
  property bool formOpen: false
  property bool saving: false
  property bool loggingOut: false
  property int accountEpoch: 0
  property string saveErrorCode: ""
  property string formEmail: ""
  property string formPassword: ""
  property string formRegion: "EU"
  property string formPatientId: ""
  property bool formEmailEdited: false
  property bool formRegionEdited: false
  property bool formPatientEdited: false

  readonly property bool outOfRange: root.snapshot !== null
    && Model.glucoseStatus(root.snapshot.current.mgdl, root.snapshot.targetLowMgdl, root.snapshot.targetHighMgdl) !== "inRange"
  readonly property string freshnessState: {
    if (!root.snapshot) return "unknown"
    var info = Model.freshnessInfo(root.snapshot.current.timestamp, root.now)
    return info ? info.state : "offline"
  }

  readonly property var hostWindow: QsWindow.window
  readonly property bool isLeader: {
    var screens = Quickshell.screens
    if (!hostWindow || !hostWindow.screen || screens.length === 0) return true
    return hostWindow.screen.name === screens[0].name
  }

  // ---- Formatting helpers --------------------------------------------------
  function num(value, decimals) { return Commons.I18n.formatNumber(value, decimals) }

  function glucoseText() {
    if (!root.snapshot) return ""
    return Model.formatGlucose(root.snapshot.current.mgdl, root.config.unit, num)
  }

  function unitText() { return strings.t("unit." + root.config.unit) }

  function trendGlyphText() {
    return root.snapshot ? Model.trendGlyph(root.snapshot.current.trendArrow) : ""
  }

  function trendLabelText() {
    if (!root.snapshot) return ""
    var key = Model.trendKey(root.snapshot.current.trendArrow)
    return key ? strings.t(key) : ""
  }

  function statusText() {
    if (!root.snapshot) return strings.t("status.noData")
    var status = Model.glucoseStatus(root.snapshot.current.mgdl, root.snapshot.targetLowMgdl, root.snapshot.targetHighMgdl)
    return strings.t("status." + status)
  }

  function statusColor() {
    if (!root.snapshot) return root.dim
    return root.outOfRange ? root.urgent : root.accent
  }

  function errorText(code) {
    return strings.t("error." + Model.normalizeErrorCode(code), strings.t("error.unexpected"))
  }

  function ageText(timestamp) {
    var info = Model.ageInfo(timestamp, root.now)
    if (!info) return ""
    if (info.unit === "now") return strings.t("age.now")
    return strings.tn("age." + info.unit, info.count).arg(Commons.I18n.formatNumber(info.count))
  }

  function freshnessText() {
    if (root.freshnessState === "stale") return strings.t("freshness.stale")
    if (root.freshnessState === "offline") return strings.t("freshness.offline")
    return strings.t("freshness.fresh")
  }

  function freshnessMarker() {
    if (root.freshnessState === "stale") return "!"
    if (root.freshnessState === "offline") return "×"
    return ""
  }

  function staleDetailText() {
    if (!root.snapshot) return ""
    var age = root.ageText(root.snapshot.current.timestamp)
    if (root.errorCode === "") return age
    var parts = []
    if (root.freshnessState !== "fresh" && root.freshnessState !== "unknown")
      parts.push(root.freshnessText())
    parts.push(strings.t("panel.stale"))
    if (age !== "") parts.push(age)
    return parts.join(" · ")
  }

  function sensorDurationText(seconds) {
    var total = Math.max(0, Math.floor(seconds))
    if (total >= 86400) {
      var days = Math.floor(total / 86400)
      var hours = Math.floor((total % 86400) / 3600)
      if (hours > 0) return strings.t("duration.dayHour").arg(days).arg(hours)
      return strings.t("duration.days").arg(days)
    }
    if (total >= 3600) {
      var wholeHours = Math.floor(total / 3600)
      var minutes = Math.floor((total % 3600) / 60)
      if (minutes > 0) return strings.t("duration.hourMin").arg(wholeHours).arg(minutes)
      return strings.t("duration.hours").arg(wholeHours)
    }
    return strings.t("duration.minutes").arg(Math.max(1, Math.floor(total / 60)))
  }

  function sensorText() {
    var info = root.sensorInfo
    if (!info) return ""
    if (info.state === "expired") return strings.t("sensor.expired")
    if (info.state === "warming")
      return strings.t("sensor.warming").arg(root.sensorDurationText(info.warmupRemainingSeconds))
    return strings.t("sensor.remaining").arg(root.sensorDurationText(info.remainingSeconds))
  }

  function sensorWarningText() {
    var info = root.sensorInfo
    if (!info) return ""
    if (info.state === "expired") return strings.t("sensor.expiredHint")
    if (info.state === "warming") return root.sensorText()
    if (info.state === "ending")
      return strings.t("sensor.ending").arg(root.sensorDurationText(info.remainingSeconds))
    return ""
  }

  function targetText() {
    if (!root.snapshot) return ""
    var low = Model.formatGlucose(root.snapshot.targetLowMgdl, root.config.unit, num)
    var high = Model.formatGlucose(root.snapshot.targetHighMgdl, root.config.unit, num)
    return strings.t("panel.targetRange").arg(low).arg(high).arg(root.unitText())
  }

  function fetchedText() {
    if (!root.snapshot || root.snapshot.fetchedAt <= 0) return ""
    return strings.t("panel.fetchedAt").arg(root.formatLocale.toString(new Date(root.snapshot.fetchedAt * 1000), "d MMM HH:mm"))
  }

  function timeLabel(epochSeconds) {
    return root.formatLocale.toString(new Date(epochSeconds * 1000), "HH:mm")
  }

  function rangeLabel(hours) {
    return strings.tn("range.hours", hours).arg(Commons.I18n.formatNumber(hours))
  }

  function refreshLabel() {
    if (root.config.refreshMinutes <= 0) return strings.t("refresh.off")
    return strings.t("refresh.short").arg(Commons.I18n.formatNumber(root.config.refreshMinutes))
  }

  function alertsLabel() {
    return root.config.alerts ? strings.t("alerts.on") : strings.t("alerts.off")
  }

  function alertOptionLabel(minutes) {
    return strings.t("alerts.option").arg(Commons.I18n.formatNumber(minutes))
  }


  function saveErrorText() {
    var code = root.saveErrorCode
    if (code === "") return ""
    var allowed = ["invalid_email", "invalid_password", "invalid_region",
      "invalid_patient_id", "invalid_input", "save_failed", "busy",
      "bad_credentials", "rate_limited", "network", "auth", "no_connection",
      "invalid_response", "conflict", "unexpected"]
    if (allowed.indexOf(code) === -1) code = "unexpected"
    return strings.t("form.error." + code)
  }

  function heroTitle() {
    var base = strings.t("panel.title")
    var name = root.snapshot ? root.snapshot.patient.name : ""
    return name ? base + " · " + name : base
  }

  function heroMeta() {
    if (root.snapshot) return root.ageText(root.snapshot.current.timestamp)
    if (root.errorCode !== "") return root.errorText(root.errorCode)
    if (root.loading || !root.hasFetched) return strings.t("panel.loading")
    return strings.t("status.noData")
  }

  function barLabel() {
    if (root.snapshot) {
      var glyph = Model.trendGlyph(root.snapshot.current.trendArrow)
      var marker = root.freshnessMarker()
      return root.glucoseText() + (glyph ? " " + glyph : "") + (marker ? " " + marker : "")
    }
    if (root.loading) return "…"
    return "—"
  }

  // A vertical bar is only barSize wide, so the value and trend arrow are
  // stacked on separate lines instead of overflowing the bar sideways.
  function verticalLines() {
    if (root.snapshot) {
      var lines = [root.glucoseText()]
      var glyph = Model.trendGlyph(root.snapshot.current.trendArrow)
      if (glyph) lines.push(glyph)
      var marker = root.freshnessMarker()
      if (marker) lines.push(marker)
      return lines
    }
    if (root.loading) return ["…"]
    return ["—"]
  }

  // Shared tooltip sink: everything dynamic is neutralized before it leaves
  // the plugin, in addition to Model.normalizeSnapshot sanitizing names.
  function tooltipText() {
    var parts = [strings.t("panel.title")]
    if (root.snapshot) {
      if (root.snapshot.patient.name) parts.push(root.snapshot.patient.name)
      var glyph = Model.trendGlyph(root.snapshot.current.trendArrow)
      parts.push(root.glucoseText() + " " + root.unitText() + (glyph ? " " + glyph : ""))
      parts.push(root.statusText())
      var age = root.ageText(root.snapshot.current.timestamp)
      if (age) parts.push(age)
      if (root.freshnessState !== "fresh") parts.push(root.freshnessText())
      if (root.sensorWarningText() !== "") parts.push(root.sensorWarningText())
      if (root.alertState.delivery && root.alertState.delivery.status === "failed")
        parts.push(strings.t("alerts.deliveryFailed"))
      if (root.errorCode !== "") parts.push(root.errorText(root.errorCode))
    } else if (root.errorCode !== "") {
      parts.push(root.errorText(root.errorCode))
    } else {
      parts.push(strings.t("status.noData"))
    }
    return Model.sanitizeText(parts.join(" · "), 200)
  }

  // ---- Fetching, alerts and cache sync ------------------------------------
  function clearSharedError() {
    root.sharedErrorPresent = false
    root.sharedErrorCode = ""
    root.sharedErrorSessionId = ""
  }

  function applySnapshotResult(parsed, source) {
    var src = source || "fetch"
    if (parsed.ok) {
      var keepShared = src === "cache" && root.sharedErrorPresent
      if (keepShared && root.sharedErrorSessionId !== "" && parsed.sessionId !== ""
          && root.sharedErrorSessionId !== parsed.sessionId) {
        root.clearSharedError()
        keepShared = false
      }
      var sameSession = !root.snapshot || !root.snapshot.sessionId || !parsed.sessionId
        || root.snapshot.sessionId === parsed.sessionId
      var keepFetch = src === "cache" && root.errorSource === "fetch" && sameSession && root.errorCode !== "missing_credentials"
      root.snapshot = parsed
      if (src === "fetch") {
        root.clearSharedError()
        root.errorCode = ""
        root.errorSource = ""
      } else if (keepShared) {
        root.errorCode = root.sharedErrorCode
        root.errorSource = "shared"
      } else if (keepFetch) {
        root.errorSource = "fetch"
      } else {
        root.errorCode = ""
        root.errorSource = ""
      }
      root.maybeNotify(parsed)
    } else {
      // Without credentials old readings must not linger; other errors keep
      // the last snapshot visible with a stale warning.
      if (parsed.errorCode === "missing_credentials") {
        root.snapshot = null
        if (!root.formOpen && !root.pendingRefresh && !root.saving) root.enterSetup()
      }
      root.errorCode = parsed.errorCode
      root.errorSource = src
    }
    root.hasFetched = true
  }

  function applyCacheText(raw) {
    if (root.pendingRefresh || root.loggingOut || root.saving) return
    root.applySnapshotResult(Model.parseResult(raw), "cache")
    root.now = Date.now()
  }

  function applyErrorStateText(raw) {
    if (root.loggingOut || root.saving) return
    var data = null
    if (String(raw || "").length <= 65536) {
      try { data = JSON.parse(String(raw || "")) } catch (e) { data = null }
    }
    if (!data || typeof data !== "object" || Array.isArray(data) || data.ok !== false
        || typeof data.errorCode !== "string") {
      root.clearSharedErrorFromFile()
      return
    }
    var code = Model.normalizeErrorCode(data.errorCode)
    var sid = typeof data.sessionId === "string" && /^[0-9a-f]{32}$/.test(data.sessionId)
      ? data.sessionId : ""
    if (root.snapshot && root.snapshot.sessionId && sid && root.snapshot.sessionId !== sid) {
      root.clearSharedErrorFromFile()
      return
    }
    root.sharedErrorPresent = true
    root.sharedErrorCode = code
    root.sharedErrorSessionId = sid
    root.applySnapshotResult({ ok: false, errorCode: code }, "shared")
  }

  function clearSharedErrorFromFile() {
    var previous = root.sharedErrorCode
    var clearActive = root.errorSource === "shared" && previous !== "" && root.errorCode === previous
    root.clearSharedError()
    if (clearActive) {
      root.errorCode = ""
      root.errorSource = ""
    }
  }

  function clearErrorStateFromFile(fileExisted) {
    root.clearSharedErrorFromFile()
    if (fileExisted === true && root.errorSource === "fetch") {
      root.errorCode = ""
      root.errorSource = ""
    }
  }

  function applyAlertStateText(raw) {
    if (root.loggingOut || root.saving) return
    var loaded = Model.parseAlertState(String(raw || ""))
    var current = root.alertState || Model.parseAlertState("")
    // Never let an older async file read roll back a cooldown we just claimed.
    if (Lifecycle.alertStateIsNewer(current, loaded)) loaded = current
    root.alertState = loaded
    root.alertStateLoaded = true
    if (root.snapshot) root.maybeNotify(root.snapshot)
  }

  function schedulePendingRefresh() {
    if (root.refreshScheduled) return
    root.refreshScheduled = true
    Qt.callLater(root.drainPendingRefresh)
  }

  function drainPendingRefresh() {
    root.refreshScheduled = false
    var action = Lifecycle.pendingRefreshAction({
      loggingOut: root.loggingOut,
      logoutRunning: logoutProcess.running,
      saving: root.saving,
      saveRunning: saveProcess.running,
      pendingRefresh: root.pendingRefresh,
      running: fetchProcess.running
    })
    if (action === "clear") {
      root.pendingRefresh = false
      return
    }
    if (action !== "start") return
    root.pendingRefresh = false
    root.startFetch()
  }

  function terminateProcess(proc, timer) {
    if (!proc.running) {
      timer.stop()
      return
    }
    var pid = proc.processId
    if (Lifecycle.validPid(pid)) proc.signal(15)
    else proc.terminateRequested = true
    timer.restart()
  }

  function forceKillProcess(proc, timer) {
    timer.stop()
    if (!proc.running) return
    var pid = proc.processId
    if (Lifecycle.validPid(pid)) proc.signal(9)
  }

  function finishFetch(raw) {
    var epoch = fetchProcess.epoch
    fetchProcess.epoch = -1
    fetchProcess.terminateRequested = false
    root.stopFetchWatchdogs()
    root.loading = false
    root.now = Date.now()
    // A fetch from before logout or from another account epoch must never
    // repopulate the panel.
    var disposition = Lifecycle.fetchResultDisposition({
      loggingOut: root.loggingOut,
      pendingRefresh: root.pendingRefresh,
      epoch: epoch,
      accountEpoch: root.accountEpoch
    })
    if (disposition === "restart") {
      root.schedulePendingRefresh()
      return
    }
    if (disposition !== "apply") return
    root.applySnapshotResult(Model.parseResult(String(raw || "").trim()))
  }

  function finishFetchStartFailed() {
    fetchProcess.epoch = -1
    fetchProcess.terminateRequested = false
    root.stopFetchWatchdogs()
    root.loading = false
    root.now = Date.now()
    root.hasFetched = true
    if (root.loggingOut) return
    if (root.pendingRefresh) {
      root.schedulePendingRefresh()
      return
    }
    root.lastAttemptAt = 0
    root.errorCode = "unexpected"
    root.errorSource = "fetch"
  }

  // Out-of-range notifications: leader only, at most one per alertMinutes,
  // never twice for the same reading, and never for stale readings.
  function playAlertSound(sound) {
    var event = Model.alertSoundEvent(sound || root.config.alertSound)
    soundProcess.command = ["/usr/bin/canberra-gtk-play", "--id=" + event]
    soundProcess.running = true
  }

  function alertCooldownExpected(state) {
    var s = state || Model.parseAlertState("")
    return {
      lastAlertAt: s.lastAlertAt,
      lastAlertedReadingAt: s.lastAlertedReadingAt,
      lastStatus: s.lastStatus,
      lastPatientId: s.lastPatientId,
      lastSessionId: s.lastSessionId
    }
  }

  function stopAlertClaimWatchdogs() {
    alertClaimWatchdog.stop()
    alertClaimKillTimer.stop()
  }

  function stopAlertResultWatchdogs() {
    alertResultWatchdog.stop()
    alertResultKillTimer.stop()
  }

  function stopNotifyWatchdogs() {
    notifyWatchdog.stop()
    notifyKillTimer.stop()
  }

  function maybeNotify(snap) {
    if (root.alertInFlight) return
    if (!Lifecycle.canNotify({
      isLeader: root.isLeader,
      saving: root.saving,
      pendingRefresh: root.pendingRefresh,
      loggingOut: root.loggingOut,
      alertStateLoaded: root.alertStateLoaded,
      hasSnapshot: !!(snap && snap.ok)
    })) return
    var patientId = snap.patient && snap.patient.patientId ? snap.patient.patientId : ""
    if (!snap.sessionId || !patientId) return
    var result = Model.evaluateAlert(snap, root.alertState, Date.now(), root.config)
    if (!result.notify) return
    var notification = Model.buildAlertNotification(snap, root.config.unit, num, function(key) {
      return strings.t(key)
    })
    if (!notification) return
    var attemptKey = snap.sessionId + ":" + patientId + ":" + snap.current.timestamp + ":" + result.status
    if (root.alertFailedKey === attemptKey) return
    alertClaimProcess.attemptKey = attemptKey
    var nowMs = Date.now()
    var payload = {
      sessionId: snap.sessionId,
      patientId: patientId,
      readingTimestamp: snap.current.timestamp,
      status: result.status,
      nowMs: nowMs,
      expected: root.alertCooldownExpected(root.alertState)
    }
    alertClaimProcess.epoch = root.accountEpoch
    alertClaimProcess.sessionId = snap.sessionId
    alertClaimProcess.patientId = patientId
    alertClaimProcess.readingTimestamp = snap.current.timestamp
    alertClaimProcess.alertStatus = result.status
    alertClaimProcess.notificationTitle = notification.title
    alertClaimProcess.notificationBody = notification.body
    alertClaimProcess.payload = JSON.stringify(payload)
    alertClaimProcess.started = false
    alertClaimProcess.terminateRequested = false
    alertClaimProcess.running = true
    root.alertClaimInFlight = true
    alertClaimKillTimer.stop()
    alertClaimWatchdog.restart()
  }

  function finishAlertClaimStartFailed() {
    if (!root.alertClaimInFlight) return
    root.stopAlertClaimWatchdogs()
    alertClaimProcess.payload = ""
    if (alertClaimProcess.attemptKey !== "") {
      root.alertFailedKey = alertClaimProcess.attemptKey
      alertClaimProcess.attemptKey = ""
    }
    root.alertClaimInFlight = false
    alertStateFile.reload()
  }

  function onAlertClaimWatchdog() {
    if (!root.alertClaimInFlight) return
    if (alertClaimProcess.running) root.terminateProcess(alertClaimProcess, alertClaimKillTimer)
    else root.finishAlertClaimStartFailed()
  }

  function finishAlertClaim(raw) {
    if (!root.alertClaimInFlight) return
    root.stopAlertClaimWatchdogs()
    alertClaimProcess.payload = ""
    var epoch = alertClaimProcess.epoch
    var claimSession = alertClaimProcess.sessionId
    var claimPatient = alertClaimProcess.patientId
    var claimReading = alertClaimProcess.readingTimestamp
    var claimStatus = alertClaimProcess.alertStatus
    var title = alertClaimProcess.notificationTitle
    var body = alertClaimProcess.notificationBody
    var claimKey = alertClaimProcess.attemptKey
    alertClaimProcess.attemptKey = ""
    root.alertClaimInFlight = false
    var parsed = null
    try { parsed = JSON.parse(String(raw || "").trim()) } catch (e) { parsed = null }
    if (!parsed || parsed.ok !== true) {
      if (claimKey !== "") root.alertFailedKey = claimKey
      alertStateFile.reload()
      return
    }
    var validAccount = epoch === root.accountEpoch && !root.loggingOut
    if (validAccount && parsed.state) {
      root.alertState = Model.parseAlertState(parsed.state)
    }
    if (parsed.claimed !== true) {
      if (validAccount && parsed.state && claimKey !== ""
          && (parsed.reason === "conflict" || parsed.reason === "session_changed")
          && root.alertConflictRetryKey !== claimKey) {
        root.alertConflictRetryKey = claimKey
        Qt.callLater(function() {
          if (root.snapshot) root.maybeNotify(root.snapshot)
        })
      }
      return
    }
    if (typeof parsed.token !== "string" || parsed.token === "") return
    var alertsEnabled = root.config.alerts === true
    var hasSnapshot = root.snapshot !== null
    var valid = Lifecycle.canSendAlert({
      validAccount: validAccount,
      saving: root.saving,
      isLeader: root.isLeader,
      alertsEnabled: alertsEnabled,
      hasSnapshot: hasSnapshot,
      sessionMatches: hasSnapshot && root.snapshot.sessionId === claimSession,
      patientMatches: hasSnapshot && root.snapshot.patient.patientId === claimPatient,
      readingMatches: hasSnapshot && root.snapshot.current.timestamp === claimReading,
      statusMatches: hasSnapshot && Model.glucoseStatus(root.snapshot.current.mgdl,
        root.snapshot.targetLowMgdl, root.snapshot.targetHighMgdl) === claimStatus
    })
    if (!valid) {
      if (alertsEnabled && claimKey !== "") root.alertFailedKey = claimKey
      root.sendAlertResult(parsed.token, false, -1, epoch, true, claimKey)
      return
    }
    root.lastNotifyExit = -1
    notifyProcess.attemptKey = claimKey
    notifyProcess.token = parsed.token
    notifyProcess.epoch = epoch
    notifyProcess.started = false
    notifyProcess.terminateRequested = false
    notifyProcess.resultSent = false
    notifyProcess.command = [
      "/usr/bin/notify-send",
      "-a", "LibreLink Up",
      "-u", "normal",
      "-t", "10000",
      title,
      body
    ]
    root.alertDeliveryInFlight = true
    notifyProcess.running = true
    notifyWatchdog.restart()
    notifyKillTimer.stop()
    root.playAlertSound(root.config.alertSound)
  }

  function finishNotify(exitCode) {
    root.stopNotifyWatchdogs()
    if (notifyProcess.resultSent) return
    notifyProcess.resultSent = true
    var token = notifyProcess.token
    var epoch = notifyProcess.epoch
    var notifyKey = notifyProcess.attemptKey
    notifyProcess.token = ""
    notifyProcess.epoch = -1
    notifyProcess.attemptKey = ""
    notifyProcess.started = false
    notifyProcess.terminateRequested = false
    root.lastNotifyExit = exitCode
    if (token !== "" && root.alertDeliveryInFlight)
      root.sendAlertResult(token, exitCode === 0, exitCode, epoch, false, notifyKey)
  }

  function finishNotifyStartFailed() {
    root.stopNotifyWatchdogs()
    if (notifyProcess.resultSent) return
    notifyProcess.resultSent = true
    var token = notifyProcess.token
    var epoch = notifyProcess.epoch
    var notifyKey = notifyProcess.attemptKey
    notifyProcess.token = ""
    notifyProcess.epoch = -1
    notifyProcess.attemptKey = ""
    notifyProcess.terminateRequested = false
    root.lastNotifyExit = -1
    if (token !== "" && root.alertDeliveryInFlight)
      root.sendAlertResult(token, false, -1, epoch, false, notifyKey)
  }

  function onNotifyWatchdog() {
    if (notifyProcess.running) root.terminateProcess(notifyProcess, notifyKillTimer)
    else root.finishNotify(-1)
  }

  function sendAlertResult(token, success, exitCode, epoch, cancelled, attemptKey) {
    alertResultProcess.epoch = epoch
    alertResultProcess.attemptKey = typeof attemptKey === "string" ? attemptKey : ""
    alertResultProcess.payload = JSON.stringify({
      token: token,
      success: success === true,
      exitCode: exitCode,
      cancelled: cancelled === true,
      nowMs: Date.now()
    })
    root.alertDeliveryInFlight = true
    alertResultProcess.started = false
    alertResultProcess.terminateRequested = false
    alertResultProcess.running = true
    alertResultWatchdog.restart()
    alertResultKillTimer.stop()
  }

  function finishAlertResultStartFailed() {
    if (!root.alertDeliveryInFlight) return
    root.stopAlertResultWatchdogs()
    alertResultProcess.payload = ""
    if (alertResultProcess.attemptKey !== "") {
      root.alertFailedKey = alertResultProcess.attemptKey
      alertResultProcess.attemptKey = ""
    }
    root.alertDeliveryInFlight = false
    alertStateFile.reload()
  }

  function onAlertResultWatchdog() {
    if (!root.alertDeliveryInFlight) return
    if (alertResultProcess.running) root.terminateProcess(alertResultProcess, alertResultKillTimer)
    else root.finishAlertResultStartFailed()
  }

  function finishAlertResult(raw) {
    if (!root.alertDeliveryInFlight) return
    root.stopAlertResultWatchdogs()
    alertResultProcess.payload = ""
    var epoch = alertResultProcess.epoch
    var resultKey = alertResultProcess.attemptKey
    alertResultProcess.attemptKey = ""
    root.alertDeliveryInFlight = false
    var parsed = null
    try { parsed = JSON.parse(String(raw || "").trim()) } catch (e) { parsed = null }
    if (!parsed || parsed.ok !== true || parsed.applied !== true) {
      if (resultKey !== "") root.alertFailedKey = resultKey
      alertStateFile.reload()
      return
    }
    if (parsed.state && epoch === root.accountEpoch && !root.loggingOut) {
      root.alertState = Model.parseAlertState(parsed.state)
    }
    alertStateFile.reload()
  }

  // ---- In-panel login form ------------------------------------------------
  function sanitizeInput(value, limit) {
    if (typeof value !== "string") return ""
    return value.replace(/[\u0000-\u001f\u007f-\u009f]/g, "").slice(0, limit)
  }

  function startAccountInfo() {
    if (!root.formOpen) return
    if (accountInfoProcess.running) {
      accountInfoProcess.restartRequested = true
      return
    }
    accountInfoProcess.restartRequested = false
    accountInfoProcess.started = false
    accountInfoProcess.terminateRequested = false
    accountInfoProcess.runToken = root.accountInfoSeq
    accountInfoProcess.running = true
    accountInfoKillTimer.stop()
    accountInfoWatchdog.restart()
  }

  function openForm() {
    if (root.formOpen) return
    root.formOpen = true
    root.saveErrorCode = ""
    root.formEmail = ""
    root.formPassword = ""
    root.formRegion = "EU"
    root.formPatientId = ""
    root.formEmailEdited = false
    root.formRegionEdited = false
    root.formPatientEdited = false
    if (regionDropdown) regionDropdown.value = "EU"
    root.accountInfoSeq += 1
    root.startAccountInfo()
    Qt.callLater(function() {
      if (root.formOpen && emailField) emailField.forceActiveFocus()
    })
  }

  function enterSetup() {
    // Only surface the sign-in form while the panel is open; opening it in the
    // background must not leave formOpen stuck while the panel is hidden.
    if (root.formOpen || root.settingsOpen || !root.opened) return
    root.openForm()
  }

  function applyAccountInfo(raw) {
    if (!root.formOpen) return
    var info = null
    try { info = JSON.parse(String(raw || "").trim()) } catch (e) { info = null }
    if (!info || info.ok !== true) return
    if (!root.formEmailEdited && typeof info.email === "string")
      root.formEmail = root.sanitizeInput(info.email, 254)
    if (!root.formRegionEdited && typeof info.region === "string"
        && root.regionOptions.indexOf(info.region) !== -1) {
      root.formRegion = info.region
      if (regionDropdown) regionDropdown.value = info.region
    }
    if (!root.formPatientEdited && typeof info.patientId === "string")
      root.formPatientId = root.sanitizeInput(info.patientId.trim(), 64)
    // Email and region are prefilled, so continue with the password, unless
    // the user already started typing while the lookup was in flight.
    if (!root.formEmailEdited && !root.formRegionEdited && !root.formPatientEdited) {
      Qt.callLater(function() {
        if (root.formOpen && passwordField) passwordField.forceActiveFocus()
      })
    }
  }

  function finishAccountInfo(raw, token) {
    accountInfoWatchdog.stop()
    accountInfoKillTimer.stop()
    if (token === root.accountInfoSeq && root.formOpen) root.applyAccountInfo(raw)
    if (accountInfoProcess.restartRequested) {
      accountInfoProcess.restartRequested = false
      Qt.callLater(root.startAccountInfo)
    }
  }

  function finishAccountInfoFailed() {
    accountInfoWatchdog.stop()
    accountInfoKillTimer.stop()
    accountInfoProcess.terminateRequested = false
    if (accountInfoProcess.restartRequested) {
      accountInfoProcess.restartRequested = false
      Qt.callLater(root.startAccountInfo)
    }
  }

  function onAccountInfoWatchdog() {
    accountInfoWatchdog.stop()
    if (accountInfoProcess.running) {
      accountInfoProcess.runToken = -1
      root.terminateProcess(accountInfoProcess, accountInfoKillTimer)
    }
  }

  function cancelForm() {
    root.formOpen = false
    root.saveErrorCode = ""
    root.formPassword = ""
    root.accountInfoSeq += 1
  }

  function submitCredentials() {
    if (root.loggingOut || logoutProcess.running) return
    if (root.saving || saveProcess.running) {
      if (saveProcess.running && !root.saving) {
        root.saveErrorCode = "busy"
        Qt.callLater(function() { if (passwordField) passwordField.forceActiveFocus() })
      }
      return
    }
    var email = String(root.formEmail || "").trim()
    var password = String(root.formPassword || "")
    var patientId = String(root.formPatientId || "").trim()
    var at = email.indexOf("@")
    if (!email || email.length > 254 || at <= 0 || at !== email.lastIndexOf("@") || /\s/.test(email)) {
      root.saveErrorCode = "invalid_email"
      return
    }
    if (!password || password.length > 512) {
      root.saveErrorCode = "invalid_password"
      return
    }
    if (patientId && !/^[A-Za-z0-9-]{1,64}$/.test(patientId)) {
      root.saveErrorCode = "invalid_patient_id"
      return
    }
    if (root.regionOptions.indexOf(root.formRegion) === -1) {
      root.saveErrorCode = "invalid_region"
      return
    }
    root.formEmail = email
    root.formPatientId = patientId
    root.saveErrorCode = ""
    root.saving = true
    saveProcess.payload = JSON.stringify({
      email: email,
      password: password,
      region: root.formRegion,
      patientId: patientId,
      version: root.config.lluVersion
    })
    // Stop an in-flight refresh before saving: it must not hold the helper lock
    // or write the old account's cache while the new credentials are saved.
    root.cancelFetch()
    saveProcess.started = false
    saveProcess.terminateRequested = false
    saveProcess.running = true
    saveKillTimer.stop()
    saveWatchdog.restart()
  }

  function finishSaveStartFailed() {
    saveWatchdog.stop()
    saveKillTimer.stop()
    saveProcess.payload = ""
    if (!root.saving) {
      if (root.pendingRefresh) root.schedulePendingRefresh()
      return
    }
    root.saving = false
    root.saveErrorCode = "unexpected"
    if (root.pendingRefresh) root.schedulePendingRefresh()
    Qt.callLater(function() { if (passwordField) passwordField.forceActiveFocus() })
  }

  function finishSave(raw) {
    saveWatchdog.stop()
    saveKillTimer.stop()
    saveProcess.payload = ""
    if (!root.saving) {
      if (root.pendingRefresh) root.schedulePendingRefresh()
      return
    }
    root.saving = false
    var result = null
    try { result = JSON.parse(String(raw || "").trim()) } catch (e) { result = null }
    if (result && result.ok === true) {
      root.formOpen = false
      root.settingsOpen = false
      root.saveErrorCode = ""
      root.formPassword = ""
      root.errorCode = ""
      root.clearSharedError()
      root.errorSource = ""
      // Drop the previous account's reading and alert cooldown before fetching
      // with the new credentials.
      root.snapshot = null
      root.hasFetched = false
      root.accountEpoch += 1
      root.pendingRefresh = true
      root.alertState = Model.parseAlertState("")
      root.alertStateLoaded = true
      root.lastNotifyExit = -1
      alertStateFile.reload()
      errorStateFile.reload()
      root.schedulePendingRefresh()
      return
    }
    var code = result && typeof result.errorCode === "string" ? result.errorCode : "unexpected"
    var allowed = ["invalid_email", "invalid_password", "invalid_region",
      "invalid_patient_id", "invalid_input", "save_failed", "busy",
      "bad_credentials", "rate_limited", "network", "auth", "no_connection",
      "invalid_response", "conflict"]
    if (allowed.indexOf(code) === -1) code = "unexpected"
    root.saveErrorCode = code
    if (root.pendingRefresh) root.schedulePendingRefresh()
    Qt.callLater(function() { if (passwordField) passwordField.forceActiveFocus() })
  }

  function onSaveWatchdog() {
    saveWatchdog.stop()
    if (!root.saving) return
    root.saving = false
    saveProcess.payload = ""
    root.saveErrorCode = "unexpected"
    if (saveProcess.running) root.terminateProcess(saveProcess, saveKillTimer)
    if (root.pendingRefresh) root.schedulePendingRefresh()
    Qt.callLater(function() { if (passwordField) passwordField.forceActiveFocus() })
  }

  // ---- Account sign-out ----------------------------------------------------
  function logout() {
    if (root.loggingOut || root.saving || logoutProcess.running) return
    root.accountEpoch += 1
    root.settingsOpen = false
    root.loggingOut = true
    root.pendingRefresh = false
    root.loading = false
    root.formOpen = false
    root.saveErrorCode = ""
    root.formPassword = ""
    root.now = Date.now()
    root.cancelFetch()
    logoutProcess.started = false
    logoutProcess.terminateRequested = false
    logoutProcess.running = true
    logoutKillTimer.stop()
    logoutWatchdog.restart()
  }

  function finishLogout(raw) {
    logoutWatchdog.stop()
    logoutKillTimer.stop()
    if (!root.loggingOut) return
    root.loggingOut = false
    var parsed = null
    try { parsed = JSON.parse(String(raw || "").trim()) } catch (e) { parsed = null }
    root.now = Date.now()
    if (parsed && parsed.ok === true) {
      root.pendingRefresh = false
      root.loading = false
      root.formOpen = false
      root.saveErrorCode = ""
      root.formPassword = ""
      root.snapshot = null
      root.errorCode = "missing_credentials"
      root.errorSource = ""
      root.clearSharedError()
      root.hasFetched = true
      root.alertState = Model.parseAlertState("")
      root.alertStateLoaded = true
      root.lastNotifyExit = -1
      alertStateFile.reload()
      errorStateFile.reload()
      root.enterSetup()
      return
    }
    root.errorCode = parsed && typeof parsed.errorCode === "string" ? Model.normalizeErrorCode(parsed.errorCode) : "unexpected"
    root.hasFetched = true
    if (root.snapshot === null) cacheFile.reload()
    if (root.pendingRefresh) root.schedulePendingRefresh()
  }

  function finishLogoutStartFailed() {
    logoutWatchdog.stop()
    logoutKillTimer.stop()
    if (!root.loggingOut) return
    root.loggingOut = false
    root.errorCode = "unexpected"
    root.hasFetched = true
    root.now = Date.now()
    if (root.snapshot === null) cacheFile.reload()
  }

  function onLogoutWatchdog() {
    logoutWatchdog.stop()
    if (!root.loggingOut) return
    root.loggingOut = false
    root.errorCode = "unexpected"
    root.hasFetched = true
    root.now = Date.now()
    if (logoutProcess.running) root.terminateProcess(logoutProcess, logoutKillTimer)
    if (root.snapshot === null) cacheFile.reload()
  }

  // The helper bounds a whole refresh with its own deadline; these timers are
  // the widget-side watchdog so a stuck process can never freeze loading or
  // block future refreshes, logout and credential changes.
  function stopFetchWatchdogs() {
    fetchWatchdog.stop()
    fetchKillTimer.stop()
  }

  function cancelFetch() {
    fetchWatchdog.stop()
    fetchProcess.epoch = -1
    root.loading = false
    if (!fetchProcess.running) {
      fetchKillTimer.stop()
      return
    }
    root.terminateProcess(fetchProcess, fetchKillTimer)
  }

  function onFetchWatchdog() {
    fetchWatchdog.stop()
    if (fetchProcess.running) {
      fetchProcess.epoch = -1
      root.terminateProcess(fetchProcess, fetchKillTimer)
    }
    root.loading = false
    root.now = Date.now()
    root.hasFetched = true
    if (root.loggingOut) return
    if (root.pendingRefresh) {
      root.schedulePendingRefresh()
      return
    }
    root.lastAttemptAt = 0
    root.errorCode = "network"
    root.errorSource = "fetch"
  }

  function startFetch() {
    if (root.loggingOut || logoutProcess.running) {
      root.pendingRefresh = false
      return
    }
    if (root.saving || saveProcess.running) {
      root.pendingRefresh = true
      return
    }
    if (fetchProcess.running) {
      root.pendingRefresh = true
      return
    }
    root.lastAttemptAt = Date.now()
    root.loading = true
    fetchProcess.epoch = root.accountEpoch
    fetchProcess.started = false
    fetchProcess.terminateRequested = false
    fetchProcess.running = true
    fetchKillTimer.stop()
    fetchWatchdog.restart()
  }

  function refresh() {
    var decision = Lifecycle.refreshDecision({
      loggingOut: root.loggingOut,
      logoutRunning: logoutProcess.running,
      saving: root.saving,
      saveRunning: saveProcess.running,
      running: fetchProcess.running,
      epoch: fetchProcess.epoch,
      accountEpoch: root.accountEpoch
    })
    if (decision === "queue") {
      root.pendingRefresh = true
      root.schedulePendingRefresh()
      return
    }
    if (decision !== "start") return
    root.startFetch()
  }

  FileView {
    id: cacheFile
    property bool hadFile: false
    path: root.cachePath
    watchChanges: true
    atomicWrites: true
    printErrors: false
    onFileChanged: reload()
    onLoaded: {
      cacheFile.hadFile = true
      root.applyCacheText(String(text() || ""))
    }
    onLoadFailed: {
      root.hasFetched = true
      if (!cacheFile.hadFile) return
      root.cancelFetch()
      // Another panel instance signed out, saved credentials or cleared the
      // cache. Do not guess why the file disappeared: drop the old reading and
      // let a real fetch decide between new data and the sign-in form.
      root.snapshot = null
      root.errorCode = ""
      root.clearSharedError()
      root.errorSource = ""
      if (root.opened && !root.saving && !root.loggingOut && !root.loading && !root.pendingRefresh) root.refresh()
    }
  }

  FileView {
    id: errorStateFile
    property bool hadFile: false
    path: root.errorStatePath
    watchChanges: true
    atomicWrites: true
    printErrors: false
    onFileChanged: reload()
    onLoaded: {
      errorStateFile.hadFile = true
      root.applyErrorStateText(String(text() || ""))
    }
    onLoadFailed: {
      var hadFile = errorStateFile.hadFile
      errorStateFile.hadFile = false
      root.clearErrorStateFromFile(hadFile)
    }
  }

  FileView {
    id: alertStateFile
    property bool hadFile: false
    path: root.alertStatePath
    watchChanges: true
    atomicWrites: true
    blockWrites: true
    printErrors: false
    onFileChanged: reload()
    onLoaded: {
      alertStateFile.hadFile = true
      root.applyAlertStateText(String(text() || ""))
    }
    onLoadFailed: {
      root.alertState = Model.parseAlertState("")
      root.alertStateLoaded = true
      // Only a missing file at first load may trigger an alert. A later
      // deletion means logout or credentials were cleared by another panel.
      if (!alertStateFile.hadFile && root.snapshot) root.maybeNotify(root.snapshot)
    }
  }

  Process {
    id: logoutProcess
    property bool started: false
    property bool terminateRequested: false
    command: ["python3", root.pluginDir + "/bin/librelink_up.py", "logout"]
    onStarted: {
      logoutProcess.started = true
      if (logoutProcess.terminateRequested) {
        logoutProcess.terminateRequested = false
        if (logoutProcess.processId && logoutProcess.processId > 0) {
          logoutProcess.signal(15)
          logoutKillTimer.restart()
        }
      }
    }
    onRunningChanged: {
      if (!running && !logoutProcess.started) root.finishLogoutStartFailed()
    }
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: root.finishLogout(String(text || ""))
    }
  }

  Process {
    id: fetchProcess
    property int epoch: -1
    property bool started: false
    property bool terminateRequested: false
    command: ["python3", root.pluginDir + "/bin/librelink_up.py", "fetch", "--version", root.config.lluVersion]
    onStarted: {
      fetchProcess.started = true
      if (fetchProcess.terminateRequested) {
        fetchProcess.terminateRequested = false
        if (fetchProcess.processId && fetchProcess.processId > 0) {
          fetchProcess.signal(15)
          fetchKillTimer.restart()
        }
      }
    }
    onRunningChanged: {
      if (running) return
      if (!fetchProcess.started) root.finishFetchStartFailed()
    }
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: root.finishFetch(String(text || ""))
    }
  }

  Process {
    id: saveProcess
    property bool started: false
    property bool terminateRequested: false
    property string payload: ""
    command: ["python3", root.pluginDir + "/bin/librelink_up.py", "save-credentials"]
    stdinEnabled: true
    onStarted: {
      saveProcess.started = true
      if (saveProcess.terminateRequested) {
        saveProcess.terminateRequested = false
        if (saveProcess.processId && saveProcess.processId > 0) {
          saveProcess.signal(15)
          saveKillTimer.restart()
        }
        return
      }
      if (!root.saving) return
      write(saveProcess.payload + "\n")
      saveProcess.payload = ""
      root.formPassword = ""
    }
    onRunningChanged: {
      if (!running && !saveProcess.started) root.finishSaveStartFailed()
    }
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: root.finishSave(String(text || ""))
    }
  }

  Process {
    id: accountInfoProcess
    property bool started: false
    property bool terminateRequested: false
    property bool restartRequested: false
    property int runToken: 0
    command: ["python3", root.pluginDir + "/bin/librelink_up.py", "account-info"]
    onStarted: {
      accountInfoProcess.started = true
      if (accountInfoProcess.terminateRequested) {
        accountInfoProcess.terminateRequested = false
        if (accountInfoProcess.processId && accountInfoProcess.processId > 0) {
          accountInfoProcess.signal(15)
          accountInfoKillTimer.restart()
        }
      }
    }
    onRunningChanged: {
      if (!running && !accountInfoProcess.started) root.finishAccountInfoFailed()
    }
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: root.finishAccountInfo(String(text || ""), accountInfoProcess.runToken)
    }
  }

  Process {
    id: notifyProcess
    property string token: ""
    property int epoch: -1
    property bool started: false
    property bool terminateRequested: false
    property bool resultSent: true
    property string attemptKey: ""
    onStarted: {
      notifyProcess.started = true
      if (notifyProcess.terminateRequested) {
        notifyProcess.terminateRequested = false
        if (notifyProcess.processId && notifyProcess.processId > 0) {
          notifyProcess.signal(15)
          notifyKillTimer.restart()
        }
      }
    }
    onRunningChanged: {
      if (!running && !notifyProcess.started) root.finishNotifyStartFailed()
    }
    onExited: function(exitCode) { root.finishNotify(exitCode) }
  }

  Process {
    id: alertClaimProcess
    property bool started: false
    property bool terminateRequested: false
    property int epoch: -1
    property string sessionId: ""
    property string patientId: ""
    property real readingTimestamp: 0
    property string alertStatus: ""
    property string notificationTitle: ""
    property string notificationBody: ""
    property string payload: ""
    property string attemptKey: ""
    command: ["python3", root.pluginDir + "/bin/librelink_up.py", "alert-claim"]
    stdinEnabled: true
    onStarted: {
      alertClaimProcess.started = true
      if (alertClaimProcess.terminateRequested) {
        alertClaimProcess.terminateRequested = false
        if (alertClaimProcess.processId && alertClaimProcess.processId > 0) {
          alertClaimProcess.signal(15)
          alertClaimKillTimer.restart()
        }
        return
      }
      if (!root.alertClaimInFlight) return
      write(alertClaimProcess.payload + "\n")
      alertClaimProcess.payload = ""
    }
    onRunningChanged: {
      if (!running && !alertClaimProcess.started) root.finishAlertClaimStartFailed()
    }
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: root.finishAlertClaim(String(text || ""))
    }
  }

  Process {
    id: alertResultProcess
    property bool started: false
    property bool terminateRequested: false
    property int epoch: -1
    property string payload: ""
    property string attemptKey: ""
    command: ["python3", root.pluginDir + "/bin/librelink_up.py", "alert-result"]
    stdinEnabled: true
    onStarted: {
      alertResultProcess.started = true
      if (alertResultProcess.terminateRequested) {
        alertResultProcess.terminateRequested = false
        if (alertResultProcess.processId && alertResultProcess.processId > 0) {
          alertResultProcess.signal(15)
          alertResultKillTimer.restart()
        }
        return
      }
      if (!root.alertDeliveryInFlight) return
      write(alertResultProcess.payload + "\n")
      alertResultProcess.payload = ""
    }
    onRunningChanged: {
      if (!running && !alertResultProcess.started) root.finishAlertResultStartFailed()
    }
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: root.finishAlertResult(String(text || ""))
    }
  }

  // Periodic refresh is disclosed in the README and can be turned off with
  // the "Auto" button (refreshMinutes = 0). Only the leader fetches on a timer.
  Process {
    id: soundProcess
    onExited: function(exitCode) { root.lastSoundExit = exitCode }
  }

  Timer {
    id: fetchWatchdog
    interval: 35000
    repeat: false
    onTriggered: root.onFetchWatchdog()
  }

  Timer {
    id: fetchKillTimer
    interval: 3000
    repeat: false
    onTriggered: root.forceKillProcess(fetchProcess, fetchKillTimer)
  }

  Timer {
    id: saveWatchdog
    interval: 45000
    repeat: false
    onTriggered: root.onSaveWatchdog()
  }

  Timer {
    id: saveKillTimer
    interval: 3000
    repeat: false
    onTriggered: root.forceKillProcess(saveProcess, saveKillTimer)
  }

  Timer {
    id: logoutWatchdog
    interval: 15000
    repeat: false
    onTriggered: root.onLogoutWatchdog()
  }

  Timer {
    id: logoutKillTimer
    interval: 3000
    repeat: false
    onTriggered: root.forceKillProcess(logoutProcess, logoutKillTimer)
  }

  Timer {
    id: accountInfoWatchdog
    interval: 5000
    repeat: false
    onTriggered: root.onAccountInfoWatchdog()
  }

  Timer {
    id: accountInfoKillTimer
    interval: 3000
    repeat: false
    onTriggered: root.forceKillProcess(accountInfoProcess, accountInfoKillTimer)
  }

  Timer {
    id: alertClaimWatchdog
    interval: 10000
    repeat: false
    onTriggered: root.onAlertClaimWatchdog()
  }

  Timer {
    id: alertClaimKillTimer
    interval: 3000
    repeat: false
    onTriggered: root.forceKillProcess(alertClaimProcess, alertClaimKillTimer)
  }

  Timer {
    id: notifyWatchdog
    interval: 15000
    repeat: false
    onTriggered: root.onNotifyWatchdog()
  }

  Timer {
    id: notifyKillTimer
    interval: 3000
    repeat: false
    onTriggered: root.forceKillProcess(notifyProcess, notifyKillTimer)
  }

  Timer {
    id: alertResultWatchdog
    interval: 10000
    repeat: false
    onTriggered: root.onAlertResultWatchdog()
  }

  Timer {
    id: alertResultKillTimer
    interval: 3000
    repeat: false
    onTriggered: root.forceKillProcess(alertResultProcess, alertResultKillTimer)
  }

  Timer {
    id: autoTimer
    interval: Math.max(1, root.config.refreshMinutes) * 60000
    running: root.isLeader && root.config.refreshMinutes > 0 && !root.saving && !root.loggingOut && !saveProcess.running && !logoutProcess.running
    repeat: true
    onTriggered: root.refresh()
  }

  Timer {
    id: ageTimer
    interval: 30000
    running: true
    repeat: true
    onTriggered: {
      root.now = Date.now()
      if (Lifecycle.refreshDue({
        isLeader: root.isLeader,
        refreshMinutes: root.config.refreshMinutes,
        loggingOut: root.loggingOut,
        saving: root.saving,
        loading: root.loading,
        saveRunning: saveProcess.running,
        logoutRunning: logoutProcess.running,
        lastAttemptAt: root.lastAttemptAt,
        nowMs: root.now
      })) root.refresh()
    }
  }

  onOpenedChanged: {
    if (!opened) {
      root.settingsOpen = false
      if (root.formOpen && !root.saving && !root.loggingOut) root.cancelForm()
      return
    }
    root.now = Date.now()
    if (root.loggingOut) return
    if (root.errorCode === "missing_credentials" && !root.formOpen) root.openForm()
    if (!root.isLeader) cacheFile.reload()
    if (root.snapshot === null && root.errorCode === "" && !root.loading && !root.saving && !root.loggingOut) {
      root.refresh()
      return
    }
    if (Lifecycle.refreshOnOpenDue({
      loggingOut: root.loggingOut,
      saving: root.saving,
      loading: root.loading,
      refreshMinutes: root.config.refreshMinutes,
      fetchedAt: root.snapshot && root.snapshot.fetchedAt > 0 ? root.snapshot.fetchedAt : 0,
      lastAttemptAt: root.lastAttemptAt,
      nowMs: root.now
    })) root.refresh()
  }

  onFormatLocaleChanged: chart.requestPaint()

  onIsLeaderChanged: {
    if (root.isLeader && root.snapshot) root.maybeNotify(root.snapshot)
  }

  Component.onCompleted: {
    root.now = Date.now()
    cacheFile.reload()
    alertStateFile.reload()
    errorStateFile.reload()
    if (root.isLeader) root.refresh()
  }

  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight

  // ---- Bar button ----------------------------------------------------------
  WidgetButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    text: root.vertical ? "" : root.barLabel()
    labelVisible: !root.vertical
    hasVisualContent: root.vertical ? root.verticalLines().length > 0 : text !== ""
    fixedHeight: root.vertical ? root.verticalLines().length * root.verticalLineHeight : -1
    active: root.outOfRange
    dimmed: (!root.snapshot && !root.loading)
      || (root.snapshot !== null && root.freshnessState !== "fresh")
    horizontalMargin: 8.5
    tooltipText: root.tooltipText()

    onPressed: function(b) {
      if (b === Qt.RightButton || b === Qt.MiddleButton) root.refresh()
      else root.toggle()
    }
  }

  // Vertical bar label: value above, trend arrow below.
  Column {
    visible: root.vertical
    anchors.fill: parent
    opacity: root.snapshot !== null && root.freshnessState !== "fresh" ? 0.55 : 1

    Repeater {
      model: root.verticalLines()

      Item {
        required property var modelData
        required property int index
        width: button.width
        height: root.verticalLineHeight

        Text {
          anchors.centerIn: parent
          textFormat: Text.PlainText
          text: modelData
          color: root.outOfRange ? root.urgent : root.fg
          font.family: root.ff
          font.pixelSize: index === 0 && modelData.length > 3
            ? Math.max(8, button.fontSize * 0.8)
            : (index > 0 ? button.fontSize * 1.05 : button.fontSize)
          font.weight: index > 0 ? Font.DemiBold : Font.Medium
          renderType: Text.NativeRendering
        }
      }
    }
  }

  // ---- IPC -----------------------------------------------------------------
  IpcHandler {
    target: root.ipcTarget

    function open(): void { root.open() }
    function close(): void { root.close() }
    function show(): void { root.open() }
    function hide(): void { root.close() }
    function toggle(): void { root.toggle() }
    function refresh(): void { root.refresh() }
    function setup(): void { root.open(); root.settingsOpen = false; root.openForm() }
    function settings(): void { root.open(); root.settingsOpen = true }
    function logout(): void { root.logout() }
    function status(): string {
      return JSON.stringify({
        leader: root.isLeader,
        opened: root.opened,
        loading: root.loading,
        hasData: root.snapshot !== null,
        errorCode: root.errorCode,
        refreshMinutes: root.config.refreshMinutes,
        unit: root.config.unit,
        rangeHours: root.config.rangeHours,
        alerts: root.config.alerts,
        alertMinutes: root.config.alertMinutes,
        alertSound: root.config.alertSound,
        lastSoundExit: root.lastSoundExit,
        lastAlertAt: root.alertState.lastAlertAt,
        lastNotifyExit: root.lastNotifyExit,
        alertClaimInFlight: root.alertClaimInFlight,
        alertDeliveryInFlight: root.alertDeliveryInFlight,
        alertPending: root.alertState.pending !== null,
        lastDeliveryStatus: root.alertState.delivery ? root.alertState.delivery.status : "",
        lastDeliveryExit: root.alertState.delivery ? root.alertState.delivery.exitCode : 0,
        lastDeliveryAt: root.alertState.delivery ? root.alertState.delivery.at : 0,
        settingsOpen: root.settingsOpen,
        formOpen: root.formOpen,
        saving: root.saving,
        loggingOut: root.loggingOut,
        pendingRefresh: root.pendingRefresh
      })
    }
  }

  // ---- Popup panel ---------------------------------------------------------
  KeyboardPanel {
    id: panel
    anchorItem: button
    owner: root
    bar: root.bar
    open: root.opened
    focusTarget: keyCatcher
    contentWidth: panel.fittedContentWidth(Commons.Style.space(460))
    contentHeight: panel.fittedContentHeight(panelColumn.implicitHeight, Commons.Style.space(1040))

    PanelKeyCatcher {
      id: keyCatcher
      anchors.fill: parent
      // While an inline editor or the region dropdown owns the keyboard, let
      // it receive text and keys instead of the panel shortcuts.
      blocked: emailField.activeFocus || passwordField.activeFocus || patientField.activeFocus || regionDropdown.popupOpen
      onCloseRequested: root.close()
      onTabRequested: function(direction) { root.switchPanel(direction) }
      onTextKey: function(t) {
        if (t === "r") root.refresh()
      }

      Flickable {
        anchors.fill: parent
        contentWidth: width
        contentHeight: panelColumn.implicitHeight
        clip: true
        boundsBehavior: Flickable.StopAtBounds
        interactive: contentHeight > height

        Column {
          id: panelColumn
          width: parent.width
          spacing: Commons.Style.space(12)

          PanelHero {
            width: parent.width
            title: root.heroTitle()
            meta: root.heroMeta()
            detail: root.statusText()
            foreground: root.fg
            fontFamily: root.ff
            iconComponent: Component {
              Text {
                textFormat: Text.PlainText
                text: "󰖌"
                color: root.outOfRange ? root.urgent : Commons.Color.accent
                font.family: root.ff
                font.pixelSize: Commons.Style.font.display
              }
            }
            trailingControl: Component {
              Row {
                spacing: Commons.Style.space(4)

                PanelActionButton {
                  iconText: "󰑐"
                  tooltipText: strings.t("panel.refresh.tooltip")
                  foreground: root.fg
                  fontFamily: root.ff
                  opacity: root.loading ? 0.5 : 1
                  onClicked: root.refresh()
                }

                PanelActionButton {
                  iconText: "󰅖"
                  tooltipText: strings.t("panel.close.tooltip")
                  foreground: root.fg
                  fontFamily: root.ff
                  onClicked: root.close()
                }
              }
            }
          }

          // ---------- Reading, graph and controls (when data is available)
          Column {
            visible: root.snapshot !== null && !root.settingsOpen
            width: parent.width
            spacing: Commons.Style.space(10)

            Column {
              width: parent.width
              spacing: Commons.Style.space(6)

              Row {
                anchors.horizontalCenter: parent.horizontalCenter
                spacing: Commons.Style.space(6)
                opacity: root.freshnessState === "fresh" ? 1 : 0.55

                Text {
                  id: valueText
                  textFormat: Text.PlainText
                  text: root.glucoseText()
                  color: root.outOfRange ? root.urgent : root.fg
                  font.family: root.ff
                  // Hero read-out; deliberately oversized, outside the Commons.Style.font scale.
                  font.pixelSize: 52
                  font.bold: true
                  font.letterSpacing: -1
                }

                Text {
                  textFormat: Text.PlainText
                  text: root.unitText()
                  color: root.dim
                  font.family: root.ff
                  font.pixelSize: Commons.Style.font.body
                  topPadding: Commons.Style.space(26)
                }

                Text {
                  textFormat: Text.PlainText
                  visible: text !== ""
                  text: root.trendGlyphText()
                  color: root.outOfRange ? root.urgent : root.accent
                  font.family: root.ff
                  font.pixelSize: Commons.Style.font.subtitle
                  topPadding: Commons.Style.space(18)
                }
              }

              Row {
                anchors.horizontalCenter: parent.horizontalCenter
                spacing: Commons.Style.space(8)

                Rectangle {
                  width: pillRow.implicitWidth + Commons.Style.space(16)
                  height: pillRow.implicitHeight + Commons.Style.space(6)
                  radius: height / 2
                  color: Commons.Util.alpha(root.statusColor(), 0.14)
                  border.width: 1
                  border.color: Commons.Util.alpha(root.statusColor(), 0.35)

                  Row {
                    id: pillRow
                    anchors.centerIn: parent
                    spacing: Commons.Style.space(6)

                    Rectangle {
                      anchors.verticalCenter: parent.verticalCenter
                      width: 6
                      height: 6
                      radius: 3
                      color: root.statusColor()
                    }

                    Text {
                      textFormat: Text.PlainText
                      text: root.statusText()
                      color: root.statusColor()
                      font.family: root.ff
                      font.pixelSize: Commons.Style.font.bodySmall
                      font.bold: true
                    }
                  }
                }

                Text {
                  textFormat: Text.PlainText
                  visible: text !== ""
                  text: root.trendLabelText()
                  color: root.dim
                  font.family: root.ff
                  font.pixelSize: Commons.Style.font.bodySmall
                  topPadding: Commons.Style.space(4)
                }
              }

              Text {
                textFormat: Text.PlainText
                anchors.horizontalCenter: parent.horizontalCenter
                text: root.targetText()
                color: root.dim
                font.family: root.ff
                font.pixelSize: Commons.Style.font.caption
              }
            }

            // Stale warning: keep the last reading visible when a refresh fails
            // or the measurement itself becomes stale/offline.
            // Sensor lifetime summary and expiry warning.
            Column {
              width: parent.width
              spacing: Commons.Style.space(6)
              visible: root.sensorWarningText() !== ""

              Rectangle {
                visible: root.sensorWarningText() !== ""
                width: parent.width
                height: sensorWarningColumn.implicitHeight + Commons.Style.space(16)
                color: Commons.Util.alpha(root.urgent, 0.10)
                border.width: 1
                border.color: Commons.Util.alpha(root.urgent, 0.35)
                radius: Commons.Style.cornerRadius

                Column {
                  id: sensorWarningColumn
                  anchors.left: parent.left
                  anchors.right: parent.right
                  anchors.verticalCenter: parent.verticalCenter
                  anchors.leftMargin: Commons.Style.space(10)
                  anchors.rightMargin: Commons.Style.space(10)
                  spacing: Commons.Style.space(2)

                  Text {
                    textFormat: Text.PlainText
                    width: parent.width
                    wrapMode: Text.Wrap
                    text: root.sensorWarningText()
                    color: root.fg
                    font.family: root.ff
                    font.pixelSize: Commons.Style.font.bodySmall
                    font.bold: true
                  }
                }
              }
            }

            Rectangle {
              visible: root.errorCode !== "" || root.freshnessState !== "fresh"
              width: parent.width
              height: staleColumn.implicitHeight + Commons.Style.space(16)
              color: Commons.Util.alpha(root.urgent, 0.10)
              border.width: 1
              border.color: Commons.Util.alpha(root.urgent, 0.35)
              radius: Commons.Style.cornerRadius

              Column {
                id: staleColumn
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.verticalCenter: parent.verticalCenter
                anchors.leftMargin: Commons.Style.space(10)
                anchors.rightMargin: Commons.Style.space(10)
                spacing: Commons.Style.space(2)

                Text {
                  textFormat: Text.PlainText
                  width: parent.width
                  wrapMode: Text.Wrap
                  visible: root.errorCode !== ""
                  text: root.errorText(root.errorCode)
                  color: root.fg
                  font.family: root.ff
                  font.pixelSize: Commons.Style.font.bodySmall
                  font.bold: true
                }

                Text {
                  textFormat: Text.PlainText
                  width: parent.width
                  wrapMode: Text.Wrap
                  visible: root.errorCode === "" && root.freshnessState !== "fresh"
                  text: root.freshnessText()
                  color: root.fg
                  font.family: root.ff
                  font.pixelSize: Commons.Style.font.bodySmall
                  font.bold: true
                }

                Text {
                  textFormat: Text.PlainText
                  width: parent.width
                  wrapMode: Text.Wrap
                  text: root.staleDetailText()
                  color: root.dim
                  font.family: root.ff
                  font.pixelSize: Commons.Style.font.caption
                }

                Button {
                  visible: root.errorCode === "bad_credentials" || root.errorCode === "auth"
                  text: strings.t("setup.change")
                  bordered: true
                  foreground: root.fg
                  fontFamily: root.ff
                  fontSize: Commons.Style.font.bodySmall
                  verticalPadding: Commons.Style.space(4)
                  onClicked: root.openForm()
                }
              }
            }

            // Graph card
            Rectangle {
              width: parent.width
              height: Commons.Style.space(232)
              color: Commons.Util.alpha(root.fg, 0.04)
              border.width: 1
              border.color: Commons.Util.alpha(root.fg, 0.12)
              radius: Commons.Style.cornerRadius
              clip: true

              Canvas {
                id: chart
                anchors.fill: parent
                renderStrategy: Canvas.Cooperative

                property var snapshot: root.snapshot
                property string unit: root.config.unit
                property int rangeHours: root.config.rangeHours
                property real nowMs: root.now
                property color fgColor: root.fg
                property color accentColor: root.accent
                property color urgentColor: root.urgent
                property bool outOfRange: root.outOfRange
                property string fontFamily: root.ff
                property string formatLocaleName: Commons.I18n.formatLocale
                property bool hasData: false

                onSnapshotChanged: requestPaint()
                onUnitChanged: requestPaint()
                onRangeHoursChanged: requestPaint()
                onNowMsChanged: requestPaint()
                onFgColorChanged: requestPaint()
                onAccentColorChanged: requestPaint()
                onUrgentColorChanged: requestPaint()
                onOutOfRangeChanged: requestPaint()
                onFontFamilyChanged: requestPaint()
                onFormatLocaleNameChanged: requestPaint()
                onWidthChanged: requestPaint()
                onHeightChanged: requestPaint()
                onVisibleChanged: if (visible) requestPaint()

                onPaint: {
                  var ctx = getContext("2d")
                  ctx.reset()
                  var w = width
                  var h = height
                  if (w <= 0 || h <= 0) return

                  var pad = {
                    left: Math.round(Commons.Style.space(40)),
                    right: Math.round(Commons.Style.space(12)),
                    top: Math.round(Commons.Style.space(12)),
                    bottom: Math.round(Commons.Style.space(24))
                  }
                  var g = Model.buildGraph(chart.snapshot, {
                    nowMs: chart.nowMs,
                    unit: chart.unit,
                    rangeHours: chart.rangeHours,
                    width: w,
                    height: h,
                    padding: pad
                  })
                  chart.hasData = !g.empty
                  if (g.empty) return

                  var plot = g.plot
                  ctx.font = Commons.Style.font.caption + "px \"" + chart.fontFamily + "\""
                  ctx.lineWidth = 1

                  // Horizontal grid and value labels.
                  for (var i = 0; i < g.yTicks.length; i++) {
                    var tick = g.yTicks[i]
                    ctx.beginPath()
                    ctx.strokeStyle = Commons.Util.alpha(chart.fgColor, 0.10)
                    ctx.moveTo(plot.x, tick.y)
                    ctx.lineTo(plot.x + plot.w, tick.y)
                    ctx.stroke()

                    ctx.fillStyle = Commons.Util.alpha(chart.fgColor, 0.62)
                    ctx.textAlign = "right"
                    ctx.textBaseline = "middle"
                    ctx.fillText(Model.formatDisplayValue(tick.value, g.unit, Commons.I18n.formatNumber), plot.x - 6, tick.y)
                  }

                  // Target range band.
                  if (g.band) {
                    ctx.fillStyle = Commons.Util.alpha(chart.accentColor, 0.10)
                    ctx.fillRect(plot.x, g.band.yTop, plot.w, g.band.yBottom - g.band.yTop)
                    ctx.strokeStyle = Commons.Util.alpha(chart.accentColor, 0.30)
                    ctx.beginPath()
                    ctx.moveTo(plot.x, g.band.yTop)
                    ctx.lineTo(plot.x + plot.w, g.band.yTop)
                    ctx.moveTo(plot.x, g.band.yBottom)
                    ctx.lineTo(plot.x + plot.w, g.band.yBottom)
                    ctx.stroke()
                  }

                  // Vertical grid and time labels.
                  for (var x = 0; x < g.xTicks.length; x++) {
                    var xt = g.xTicks[x]
                    ctx.beginPath()
                    ctx.strokeStyle = Commons.Util.alpha(chart.fgColor, 0.08)
                    ctx.moveTo(xt.x, plot.y)
                    ctx.lineTo(xt.x, plot.y + plot.h)
                    ctx.stroke()

                    ctx.fillStyle = Commons.Util.alpha(chart.fgColor, 0.62)
                    ctx.textBaseline = "top"
                    ctx.textAlign = x === 0 ? "left" : (x === g.xTicks.length - 1 ? "right" : "center")
                    ctx.fillText(root.timeLabel(xt.t), xt.x, plot.y + plot.h + Math.round(Commons.Style.space(7)))
                  }

                  // Missing-data gaps: shade the interval and label it, and
                  // do not connect points across it on either side.
                  for (var gapIndex = 0; gapIndex < g.gaps.length; gapIndex++) {
                    var gap = g.gaps[gapIndex]
                    var gapX1 = Math.max(plot.x, Math.min(plot.x + plot.w, gap.x1))
                    var gapX2 = Math.max(plot.x, Math.min(plot.x + plot.w, gap.x2))
                    var gapW = gapX2 - gapX1
                    if (gapW <= 0) continue
                    ctx.fillStyle = Commons.Util.alpha(chart.urgentColor, 0.07)
                    ctx.fillRect(gapX1, plot.y, gapW, plot.h)
                    ctx.strokeStyle = Commons.Util.alpha(chart.urgentColor, 0.25)
                    ctx.lineWidth = 1
                    ctx.beginPath()
                    ctx.moveTo(gapX1, plot.y)
                    ctx.lineTo(gapX1, plot.y + plot.h)
                    ctx.moveTo(gapX2, plot.y)
                    ctx.lineTo(gapX2, plot.y + plot.h)
                    ctx.stroke()
                    if (gapW >= 44) {
                      ctx.fillStyle = Commons.Util.alpha(chart.fgColor, 0.62)
                      ctx.textAlign = "center"
                      ctx.textBaseline = "top"
                      ctx.fillText(strings.t("panel.graphGap"), (gapX1 + gapX2) / 2, plot.y + 4)
                    }
                  }

                  // History lines, split at gaps so missing data stays visible.
                  var lineColor = chart.outOfRange ? chart.urgentColor : chart.fgColor
                  ctx.lineWidth = 2
                  ctx.lineJoin = "round"
                  ctx.lineCap = "round"
                  for (var segmentIndex = 0; segmentIndex < g.segments.length; segmentIndex++) {
                    var segment = g.segments[segmentIndex]
                    if (segment.length > 1) {
                      ctx.beginPath()
                      ctx.strokeStyle = lineColor
                      ctx.moveTo(segment[0].x, segment[0].y)
                      for (var p = 1; p < segment.length; p++)
                        ctx.lineTo(segment[p].x, segment[p].y)
                      ctx.stroke()
                    } else if (segment.length === 1) {
                      ctx.beginPath()
                      ctx.fillStyle = Commons.Util.alpha(lineColor, 0.85)
                      ctx.arc(segment[0].x, segment[0].y, 3, 0, Math.PI * 2)
                      ctx.fill()
                    }
                  }

                  // Current reading dot.
                  if (g.current) {
                    var dotColor = chart.outOfRange ? chart.urgentColor : chart.accentColor
                    ctx.beginPath()
                    ctx.fillStyle = Commons.Util.alpha(dotColor, 0.20)
                    ctx.arc(g.current.x, g.current.y, Math.round(Commons.Style.space(8)), 0, Math.PI * 2)
                    ctx.fill()
                    ctx.beginPath()
                    ctx.fillStyle = dotColor
                    ctx.arc(g.current.x, g.current.y, Math.round(Commons.Style.space(4)), 0, Math.PI * 2)
                    ctx.fill()
                  }
                }
              }

              Text {
                textFormat: Text.PlainText
                anchors.centerIn: parent
                width: parent.width - Commons.Style.space(48)
                horizontalAlignment: Text.AlignHCenter
                wrapMode: Text.Wrap
                visible: !chart.hasData
                text: strings.t("panel.noGraphData")
                color: root.dim
                font.family: root.ff
                font.pixelSize: Commons.Style.font.bodySmall
              }
            }

            Text {
              textFormat: Text.PlainText
              visible: text !== ""
              width: parent.width
              wrapMode: Text.Wrap
              text: root.fetchedText()
              color: root.dim
              font.family: root.ff
              font.pixelSize: Commons.Style.font.caption
            }
          }

          // Unified settings: every existing option plus account actions lives
          // here behind the single Settings button at the bottom of the popup.
          Rectangle {
            visible: root.settingsOpen
            width: parent.width
            height: settingsColumn.implicitHeight + Commons.Style.space(24)
            color: Commons.Util.alpha(root.fg, 0.04)
            border.width: 1
            border.color: Commons.Util.alpha(root.fg, 0.12)
            radius: Commons.Style.cornerRadius

            Column {
              id: settingsColumn
              anchors.left: parent.left
              anchors.right: parent.right
              anchors.top: parent.top
              anchors.leftMargin: Commons.Style.space(12)
              anchors.rightMargin: Commons.Style.space(12)
              anchors.topMargin: Commons.Style.space(12)
              spacing: Commons.Style.space(10)

              Text {
                textFormat: Text.PlainText
                text: strings.t("settings.title")
                color: root.fg
                font.family: root.ff
                font.pixelSize: Commons.Style.font.title
                font.bold: true
              }

              Text {
                textFormat: Text.PlainText
                text: strings.t("settings.section.graph")
                color: root.dim
                font.family: root.ff
                font.pixelSize: Commons.Style.font.caption
              }

              Row {
                spacing: Commons.Style.space(6)

                Repeater {
                  model: Model.RANGE_OPTIONS
                  delegate: Button {
                    required property var modelData
                    text: root.rangeLabel(modelData)
                    selected: root.config.rangeHours === modelData
                    bordered: true
                    foreground: root.fg
                    fontFamily: root.ff
                    fontSize: Commons.Style.font.bodySmall
                    verticalPadding: Commons.Style.space(4)
                    onClicked: root.setSetting("rangeHours", modelData)
                  }
                }
              }
              Text {
                textFormat: Text.PlainText
                text: strings.t("settings.section.refresh")
                color: root.dim
                font.family: root.ff
                font.pixelSize: Commons.Style.font.caption
              }

              Row {
                spacing: Commons.Style.space(6)

                Button {
                  text: root.refreshLabel()
                  bordered: true
                  foreground: root.fg
                  fontFamily: root.ff
                  fontSize: Commons.Style.font.bodySmall
                  verticalPadding: Commons.Style.space(4)
                  tooltipText: strings.t("refresh.tooltip")
                  onClicked: root.setSetting("refreshMinutes", Model.nextRefresh(root.config.refreshMinutes))
                }
              }
              Text {
                textFormat: Text.PlainText
                text: strings.t("settings.section.units")
                color: root.dim
                font.family: root.ff
                font.pixelSize: Commons.Style.font.caption
              }

              Row {
                spacing: Commons.Style.space(6)

                Repeater {
                  model: [{ key: "mmol" }, { key: "mgdl" }]
                  delegate: Button {
                    required property var modelData
                    text: strings.t("unit." + modelData.key)
                    selected: root.config.unit === modelData.key
                    bordered: true
                    foreground: root.fg
                    fontFamily: root.ff
                    fontSize: Commons.Style.font.bodySmall
                    verticalPadding: Commons.Style.space(4)
                    onClicked: root.setSetting("unit", modelData.key)
                  }
                }
              }
              Text {
                textFormat: Text.PlainText
                text: strings.t("settings.section.alerts")
                color: root.dim
                font.family: root.ff
                font.pixelSize: Commons.Style.font.caption
              }

              Row {
                spacing: Commons.Style.space(6)

                Button {
                  text: root.alertsLabel()
                  selected: root.config.alerts
                  bordered: true
                  foreground: root.fg
                  fontFamily: root.ff
                  fontSize: Commons.Style.font.bodySmall
                  verticalPadding: Commons.Style.space(4)
                  tooltipText: strings.t("alerts.tooltip")
                  onClicked: root.setSetting("alerts", !root.config.alerts)
                }

                Repeater {
                  model: root.config.alerts ? Model.ALERT_OPTIONS : []

                  delegate: Button {
                    required property var modelData
                    text: root.alertOptionLabel(modelData)
                    selected: root.config.alertMinutes === modelData
                    bordered: true
                    foreground: root.fg
                    fontFamily: root.ff
                    fontSize: Commons.Style.font.bodySmall
                    verticalPadding: Commons.Style.space(4)
                    tooltipText: strings.t("alerts.interval.tooltip")
                    onClicked: root.setSetting("alertMinutes", modelData)
                  }
                }
              }
              Text {
                textFormat: Text.PlainText
                text: strings.t("settings.section.account")
                color: root.dim
                font.family: root.ff
                font.pixelSize: Commons.Style.font.caption
              }

              Row {
                spacing: Commons.Style.space(6)

                Button {
                  text: strings.t("settings.account.change")
                  bordered: true
                  foreground: root.fg
                  fontFamily: root.ff
                  fontSize: Commons.Style.font.bodySmall
                  verticalPadding: Commons.Style.space(4)
                  enabled: !root.saving && !root.loggingOut
                  opacity: root.saving || root.loggingOut ? 0.5 : 1
                  onClicked: {
                    root.settingsOpen = false
                    root.openForm()
                  }
                }

                Button {
                  text: strings.t("settings.account.logout")
                  bordered: true
                  foreground: root.fg
                  fontFamily: root.ff
                  fontSize: Commons.Style.font.bodySmall
                  verticalPadding: Commons.Style.space(4)
                  enabled: !root.loggingOut
                  opacity: root.loggingOut ? 0.5 : 1
                  onClicked: root.logout()
                }
              }
            }
          }

          // Login form, shown for missing credentials or when the user asks to
          // change the account. Credentials are saved by the helper via stdin.
          Rectangle {
            visible: root.formOpen && !root.settingsOpen
            width: parent.width
            height: setupColumn.implicitHeight + Commons.Style.space(24)
            color: Commons.Util.alpha(root.fg, 0.04)
            border.width: 1
            border.color: Commons.Util.alpha(root.fg, 0.12)
            radius: Commons.Style.cornerRadius

            Column {
              id: setupColumn
              anchors.left: parent.left
              anchors.right: parent.right
              anchors.top: parent.top
              anchors.leftMargin: Commons.Style.space(12)
              anchors.rightMargin: Commons.Style.space(12)
              anchors.topMargin: Commons.Style.space(12)
              spacing: Commons.Style.space(8)

              Text {
                textFormat: Text.PlainText
                width: parent.width
                wrapMode: Text.Wrap
                text: strings.t("setup.title")
                color: root.fg
                font.family: root.ff
                font.pixelSize: Commons.Style.font.title
                font.bold: true
              }

              Text {
                textFormat: Text.PlainText
                width: parent.width
                wrapMode: Text.Wrap
                text: strings.t("setup.body")
                color: root.dim
                font.family: root.ff
                font.pixelSize: Commons.Style.font.bodySmall
              }

              Column {
                width: parent.width
                spacing: Commons.Style.space(4)

                Text {
                  textFormat: Text.PlainText
                  text: strings.t("setup.email")
                  color: root.dim
                  font.family: root.ff
                  font.pixelSize: Commons.Style.font.caption
                  font.bold: true
                }

                TextField {
                  id: emailField
                  width: parent.width
                  text: root.formEmail
                  placeholderText: strings.t("setup.email.placeholder")
                  foreground: root.fg
                  accent: root.accent
                  font.family: root.ff
                  font.pixelSize: Commons.Style.font.body
                  activeFocusOnPress: true
                  onTextEdited: {
                    root.formEmail = text
                    root.formEmailEdited = true
                  }
                  onAccepted: passwordField.forceActiveFocus()
                  KeyNavigation.tab: passwordField
                  Keys.onEscapePressed: function(event) { focus = false; event.accepted = true }
                }
              }

              Column {
                width: parent.width
                spacing: Commons.Style.space(4)

                Text {
                  textFormat: Text.PlainText
                  text: strings.t("setup.password")
                  color: root.dim
                  font.family: root.ff
                  font.pixelSize: Commons.Style.font.caption
                  font.bold: true
                }

                TextField {
                  id: passwordField
                  width: parent.width
                  text: root.formPassword
                  password: true
                  placeholderText: strings.t("setup.password.placeholder")
                  foreground: root.fg
                  accent: root.accent
                  font.family: root.ff
                  font.pixelSize: Commons.Style.font.body
                  activeFocusOnPress: true
                  onTextEdited: root.formPassword = text
                  onAccepted: root.submitCredentials()
                  KeyNavigation.tab: patientField
                  KeyNavigation.backtab: emailField
                  Keys.onEscapePressed: function(event) { focus = false; event.accepted = true }
                }
              }

              Row {
                width: parent.width
                spacing: Commons.Style.space(8)

                Dropdown {
                  id: regionDropdown
                  width: (parent.width - Commons.Style.space(8)) / 2
                  label: strings.t("setup.region")
                  options: root.regionOptions
                  value: root.formRegion
                  foreground: root.fg
                  fontFamily: root.ff
                  onChanged: function(value) {
                    root.formRegion = value
                    root.formRegionEdited = true
                  }
                }

                Column {
                  width: (parent.width - Commons.Style.space(8)) / 2
                  spacing: Commons.Style.space(4)

                  Text {
                    textFormat: Text.PlainText
                    text: strings.t("setup.patient")
                    color: root.dim
                    font.family: root.ff
                    font.pixelSize: Commons.Style.font.caption
                    font.bold: true
                  }

                  TextField {
                    id: patientField
                    width: parent.width
                    text: root.formPatientId
                    placeholderText: strings.t("setup.patient.placeholder")
                    foreground: root.fg
                    accent: root.accent
                    font.family: root.ff
                    font.pixelSize: Commons.Style.font.body
                    activeFocusOnPress: true
                    onTextEdited: {
                      root.formPatientId = text
                      root.formPatientEdited = true
                    }
                    onAccepted: root.submitCredentials()
                    KeyNavigation.tab: emailField
                    KeyNavigation.backtab: passwordField
                    Keys.onEscapePressed: function(event) { focus = false; event.accepted = true }
                  }
                }
              }

              Text {
                textFormat: Text.PlainText
                width: parent.width
                wrapMode: Text.Wrap
                text: strings.t("setup.hint")
                color: root.dim
                font.family: root.ff
                font.pixelSize: Commons.Style.font.caption
              }

              Text {
                textFormat: Text.PlainText
                visible: root.saveErrorCode !== ""
                width: parent.width
                wrapMode: Text.Wrap
                text: root.saveErrorText()
                color: root.urgent
                font.family: root.ff
                font.pixelSize: Commons.Style.font.bodySmall
              }

              Row {
                spacing: Commons.Style.space(6)

                Button {
                  text: root.saving ? strings.t("setup.saving") : strings.t("setup.submit")
                  bordered: true
                  foreground: root.fg
                  fontFamily: root.ff
                  fontSize: Commons.Style.font.bodySmall
                  verticalPadding: Commons.Style.space(4)
                  opacity: root.saving ? 0.55 : 1
                  onClicked: root.submitCredentials()
                }

                Button {
                  visible: root.snapshot !== null || root.errorCode !== "missing_credentials"
                  text: strings.t("setup.cancel")
                  bordered: true
                  foreground: root.fg
                  fontFamily: root.ff
                  fontSize: Commons.Style.font.bodySmall
                  verticalPadding: Commons.Style.space(4)
                  onClicked: root.cancelForm()
                }
              }
            }
          }

          // ---------- No data yet: loading, empty state, or an error
          Column {
            visible: root.snapshot === null && !root.settingsOpen
            width: parent.width
            spacing: Commons.Style.space(10)

            Text {
              textFormat: Text.PlainText
              visible: root.errorCode === "" && (root.loading || !root.hasFetched)
              width: parent.width
              wrapMode: Text.Wrap
              text: strings.t("panel.loading")
              color: root.dim
              font.family: root.ff
              font.pixelSize: Commons.Style.font.body
            }

            Column {
              visible: root.errorCode === "" && !root.loading && root.hasFetched
              width: parent.width
              spacing: Commons.Style.space(8)

              Text {
                textFormat: Text.PlainText
                width: parent.width
                wrapMode: Text.Wrap
                text: strings.t("status.noData")
                color: root.dim
                font.family: root.ff
                font.pixelSize: Commons.Style.font.body
              }

              Button {
                text: strings.t("panel.refresh")
                bordered: true
                foreground: root.fg
                fontFamily: root.ff
                fontSize: Commons.Style.font.bodySmall
                verticalPadding: Commons.Style.space(4)
                opacity: root.loading ? 0.55 : 1
                onClicked: root.refresh()
              }
            }

            // Errors when there is no cached reading to fall back to.
            Column {
              visible: root.errorCode !== "" && !root.formOpen
              width: parent.width
              spacing: Commons.Style.space(8)

              Text {
                textFormat: Text.PlainText
                width: parent.width
                wrapMode: Text.Wrap
                text: root.errorText(root.errorCode)
                color: root.urgent
                font.family: root.ff
                font.pixelSize: Commons.Style.font.body
              }

              Row {
                spacing: Commons.Style.space(6)

                Button {
                  text: strings.t("panel.refresh")
                  bordered: true
                  foreground: root.fg
                  fontFamily: root.ff
                  fontSize: Commons.Style.font.bodySmall
                  verticalPadding: Commons.Style.space(4)
                  opacity: root.loading ? 0.55 : 1
                  onClicked: root.refresh()
                }

                Button {
                  visible: root.errorCode === "bad_credentials" || root.errorCode === "auth" || root.errorCode === "missing_credentials"
                  text: strings.t("setup.change")
                  bordered: true
                  foreground: root.fg
                  fontFamily: root.ff
                  fontSize: Commons.Style.font.bodySmall
                  verticalPadding: Commons.Style.space(4)
                  onClicked: root.openForm()
                }
              }
            }
          }

          Button {
            width: parent.width
            text: root.settingsOpen ? strings.t("settings.done") : strings.t("settings.title")
            bordered: true
            foreground: root.fg
            fontFamily: root.ff
            fontSize: Commons.Style.font.bodySmall
            verticalPadding: Commons.Style.space(6)
            tooltipText: strings.t("settings.tooltip")
            onClicked: root.settingsOpen = !root.settingsOpen
          }
        }
      }
    }
  }
}
