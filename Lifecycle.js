.pragma library

// Pure decisions for the panel's fetch/save/logout state machine and alert
// bookkeeping. Keeping them free of Qt I/O makes the tricky orderings
// (Process emits streamFinished before runningChanged, timeouts, multi-panel
// reloads) directly testable.

function validPid(pid) {
  return typeof pid === "number" && isFinite(pid) && pid > 0
}

function fetchResultDisposition(state) {
  // loggingOut: discard
  // pendingRefresh: a newer account/fetch is waiting, discard and restart
  // epoch mismatch: cancelled, timed out or account changed, discard
  // otherwise apply
  if (!state || state.loggingOut) return "ignore"
  if (state.pendingRefresh) return "restart"
  if (state.epoch !== state.accountEpoch) return "ignore"
  return "apply"
}

function pendingRefreshAction(state) {
  if (!state) return "none"
  if (state.loggingOut || state.logoutRunning) return "clear"
  if (state.saving || state.saveRunning) return "wait"
  if (!state.pendingRefresh) return "none"
  if (state.running) return "wait"
  return "start"
}

function refreshDecision(state) {
  if (!state || state.loggingOut || state.logoutRunning) return "ignore"
  if (state.saving || state.saveRunning) return "queue"
  if (state.running) {
    if (state.epoch !== state.accountEpoch) return "queue"
    return "ignore"
  }
  return "start"
}

function alertStateIsNewer(current, loaded) {
  if (!current) return false
  if (!loaded) return true
  if (current.lastAlertAt !== loaded.lastAlertAt)
    return current.lastAlertAt > loaded.lastAlertAt
  if (current.lastAlertedReadingAt !== loaded.lastAlertedReadingAt)
    return current.lastAlertedReadingAt > loaded.lastAlertedReadingAt
  if (current.lastStatus !== loaded.lastStatus) return current.lastStatus > loaded.lastStatus
  if (current.lastPatientId !== loaded.lastPatientId)
    return current.lastPatientId > loaded.lastPatientId
  if (current.lastSessionId !== loaded.lastSessionId)
    return current.lastSessionId > loaded.lastSessionId
  function eventTime(state) {
    var value = 0
    if (state.pending) value = Math.max(value, state.pending.createdAt)
    if (state.delivery) value = Math.max(value, state.delivery.at)
    return value
  }
  var currentTime = eventTime(current)
  var loadedTime = eventTime(loaded)
  if (currentTime !== loadedTime) return currentTime > loadedTime
  var currentToken = current.pending ? current.pending.token : ""
  var loadedToken = loaded.pending ? loaded.pending.token : ""
  if (currentToken !== loadedToken) return currentToken > loadedToken
  var currentDelivery = current.delivery
    ? current.delivery.status + ":" + current.delivery.exitCode + ":" + current.delivery.at : ""
  var loadedDelivery = loaded.delivery
    ? loaded.delivery.status + ":" + loaded.delivery.exitCode + ":" + loaded.delivery.at : ""
  return currentDelivery > loadedDelivery
}

function canNotify(state) {
  return !!(state && state.isLeader && !state.saving && !state.pendingRefresh
    && !state.loggingOut && state.alertStateLoaded && state.hasSnapshot)
}

function canSendAlert(state) {
  return !!(state && state.validAccount && !state.saving && state.isLeader
    && state.alertsEnabled === true && state.hasSnapshot
    && state.sessionMatches && state.patientMatches
    && state.readingMatches && state.statusMatches)
}
