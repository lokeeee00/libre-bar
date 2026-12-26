import QtQuick 2.15
import QtTest 1.15
import "../../Model.js" as Model
import "../../Lifecycle.js" as Lifecycle

TestCase {
  name: "PanelLifecycleLogic"

  function test_fetch_dispositions() {
    compare(Lifecycle.fetchResultDisposition({
      loggingOut: false, pendingRefresh: false, epoch: 1, accountEpoch: 1
    }), "apply")
    compare(Lifecycle.fetchResultDisposition({
      loggingOut: false, pendingRefresh: false, epoch: -1, accountEpoch: 1
    }), "ignore")
    compare(Lifecycle.fetchResultDisposition({
      loggingOut: false, pendingRefresh: true, epoch: -1, accountEpoch: 2
    }), "restart")
    compare(Lifecycle.fetchResultDisposition({
      loggingOut: true, pendingRefresh: false, epoch: 1, accountEpoch: 1
    }), "ignore")
  }

  function test_pending_refresh_and_watchdog_decisions() {
    compare(Lifecycle.validPid(0), false)
    compare(Lifecycle.validPid(42), true)
    compare(Lifecycle.pendingRefreshAction({
      loggingOut: false, saving: true, pendingRefresh: true, running: false
    }), "wait")
    compare(Lifecycle.pendingRefreshAction({
      loggingOut: false, saving: false, pendingRefresh: true, running: false
    }), "start")
    compare(Lifecycle.refreshDecision({
      loggingOut: false, saving: false, running: true, epoch: -1, accountEpoch: 1
    }), "queue")
    compare(Lifecycle.refreshDecision({
      loggingOut: false, saving: false, running: false, epoch: -1, accountEpoch: 1
    }), "start")
  }

  function test_alert_transitions_in_qml_engine() {
    var snap = {
      ok: true,
      fetchedAt: 1800000000,
      patient: { name: "Anna", patientId: "patient-a" },
      current: { mgdl: 250, trendArrow: 4, timestamp: 1799999940, isHigh: true, isLow: false },
      targetLowMgdl: 70,
      targetHighMgdl: 180,
      graph: []
    }
    var cfg = Model.normalizeSettings({ alerts: true, alertMinutes: 5, lluVersion: "4.16.0" })
    var r = Model.evaluateAlert(snap, null, 1800000000 * 1000, cfg)
    compare(r.notify, true)
    compare(r.state.lastPatientId, "patient-a")
    compare(Model.evaluateAlert(snap, r.state, 1800000000 * 1000 + 299999, cfg).reason, "same_reading")
    compare(Model.evaluateAlert(snap, r.state, 1800000000 * 1000 + 1000, cfg).reason, "same_reading")
    compare(Lifecycle.alertStateIsNewer(r.state, { lastAlertAt: 1, lastAlertedReadingAt: 1 }), true)
    compare(Lifecycle.canNotify({
      isLeader: true, saving: false, pendingRefresh: false, loggingOut: false,
      alertStateLoaded: true, hasSnapshot: true
    }), true)
  }
}
