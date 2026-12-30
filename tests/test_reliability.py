import errno
import itertools
import importlib.util
import io
import json
import os
import stat
import tempfile
import threading
import time
import types
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location(
    "librelink_up_reliability", ROOT / "bin" / "librelink_up.py"
)
L = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(L)

NOW = 1_800_000_000
SESSION = "a" * 32
PATIENT = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def factory(ts):
    dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    return dt.strftime("%m/%d/%Y %I:%M:%S %p").replace(" 0", " ")


def point(ts, mgdl=112.0, arrow=3):
    return {
        "FactoryTimestamp": factory(ts),
        "ValueInMgPerDl": mgdl,
        "TrendArrow": arrow,
        "isHigh": False,
        "isLow": False,
    }


def connection(pid=PATIENT, ts=None, mgdl=112.0):
    return {
        "patientId": pid,
        "firstName": "Anna",
        "lastName": "Test",
        "targetLow": 70,
        "targetHigh": 180,
        "glucoseMeasurement": point(ts if ts is not None else NOW - 60, mgdl),
    }


def login_token(token):
    return {
        "status": 0,
        "data": {
            "user": {"id": "user-123"},
            "authTicket": {
                "token": token,
                "expires": NOW + 7200,
                "duration": 7200,
            },
        },
    }


def verified_auth(token="verified-token"):
    return {
        "token": token,
        "userId": "user-123",
        "expires": NOW + 7200,
        "host": L.DEFAULT_HOST,
        "obtainedAt": NOW,
    }


class ReliabilityBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.state = base / "state"
        self.creds = base / "config" / "librelink-up.json"
        self.creds.parent.mkdir(parents=True)
        self.env = mock.patch.dict(
            os.environ,
            {
                "LIBRELINK_UP_CONFIG": str(self.creds),
                "LIBRELINK_UP_STATE_DIR": str(self.state),
            },
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        self.original_save_cookies = L.save_cookies
        self.time_patch = mock.patch.object(L.time, "time", return_value=float(NOW))
        self.time_patch.start()
        self.addCleanup(self.time_patch.stop)
        self.cookie_writes = []

        def fake_save_cookies(jar, path):
            owner = getattr(jar, "owner", "")
            self.cookie_writes.append(owner)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(str(owner), encoding="utf-8")

        self.patches = [
            mock.patch.object(L, "build_opener", return_value=object()),
            mock.patch.object(
                L,
                "load_cookies",
                side_effect=lambda path: types.SimpleNamespace(
                    owner=threading.current_thread().name
                ),
            ),
            mock.patch.object(L, "save_cookies", side_effect=fake_save_cookies),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def write_config(self, session_id=SESSION, **extra):
        data = {
            "email": "user@example.com",
            "password": "pw",
            "region": "EU",
        }
        if session_id:
            data["sessionId"] = session_id
        data.update(extra)
        L.atomic_write(self.creds, json.dumps(data))
        return data

    def prewrite_auth(self, token="token-old", session_id=SESSION, obtained_at=1):
        L.write_auth(
            L.auth_path(),
            {
                "token": token,
                "userId": "user-123",
                "expires": NOW + 7200,
                "host": L.DEFAULT_HOST,
                "obtainedAt": obtained_at,
            },
            L.email_hash("user@example.com"),
            session_id,
        )

    def save_payload(self, **overrides):
        payload = {
            "email": "user@example.com",
            "password": "pw",
            "region": "EU",
            "patientId": "",
        }
        payload.update(overrides)
        with (
            mock.patch.object(L, "login", return_value=verified_auth()),
            L.fetch_lock(),
        ):
            return L.save_credentials_from_payload(payload)

    def run_fetch(self, version=None):
        try:
            return L.build_snapshot(version, deadline=time.monotonic() + 10)
        except Exception as error:  # returned to the test thread
            return error

    def start_fetch(self, name):
        result = {}

        def target():
            result["value"] = self.run_fetch()

        thread = threading.Thread(target=target, name=name)
        thread.start()
        return thread, result


class ConcurrencyReliabilityTests(ReliabilityBase):
    def test_parallel_fetch_reverse_completion_keeps_newer_reading(self):
        self.write_config()
        self.prewrite_auth()
        a_entered = threading.Event()
        release_a = threading.Event()
        calls = []

        def fake_request(
            opener, host, method, path, headers, payload=None, deadline=None
        ):
            name = threading.current_thread().name
            calls.append((name, path))
            if path == "/llu/connections":
                return {"status": 0, "data": [connection()]}
            if path.endswith("/graph"):
                if name == "A":
                    a_entered.set()
                    release_a.wait(5)
                    return {
                        "status": 0,
                        "data": {
                            "connection": connection(ts=NOW - 300, mgdl=150),
                            "graphData": [point(NOW - 300, 150)],
                        },
                    }
                return {
                    "status": 0,
                    "data": {
                        "connection": connection(ts=NOW - 60, mgdl=112),
                        "graphData": [point(NOW - 60, 112)],
                    },
                }
            raise AssertionError(path)

        with mock.patch.object(L, "request_json", side_effect=fake_request):
            thread_a, result_a = self.start_fetch("A")
            self.assertTrue(a_entered.wait(2))
            thread_b, result_b = self.start_fetch("B")
            thread_b.join(5)
            self.assertFalse(thread_b.is_alive())
            self.assertEqual(result_b["value"]["current"]["mgdl"], 112)
            release_a.set()
            thread_a.join(5)
        self.assertFalse(thread_a.is_alive())
        # The older fetch sees the newer authoritative snapshot instead of
        # rolling the cache or UI back to its older reading.
        self.assertEqual(result_a["value"]["current"]["mgdl"], 112)
        self.assertEqual(result_a["value"]["current"]["timestamp"], NOW - 60)
        cache = json.loads(L.cache_path().read_text(encoding="utf-8"))
        self.assertEqual(cache["current"]["mgdl"], 112)
        self.assertEqual(cache["current"]["timestamp"], NOW - 60)

    def test_equal_timestamp_older_fetch_cannot_overwrite_newer_correction(self):
        self.write_config()
        self.prewrite_auth()
        entered_a = threading.Event()
        release_a = threading.Event()

        def fake_request(
            opener, host, method, path, headers, payload=None, deadline=None
        ):
            name = threading.current_thread().name
            if path == "/llu/connections":
                return {"status": 0, "data": [connection()]}
            if name == "A":
                entered_a.set()
                release_a.wait(5)
                mgdl = 190.0
            else:
                mgdl = 175.0
            return {
                "status": 0,
                "data": {
                    "connection": connection(ts=NOW - 60, mgdl=mgdl),
                    "graphData": [point(NOW - 60, mgdl)],
                },
            }

        with mock.patch.object(L, "request_json", side_effect=fake_request):
            thread_a, result_a = self.start_fetch("A")
            self.assertTrue(entered_a.wait(2))
            thread_b, result_b = self.start_fetch("B")
            thread_b.join(5)
            self.assertEqual(result_b["value"]["current"]["mgdl"], 175)
            release_a.set()
            thread_a.join(5)
        self.assertEqual(result_a["value"]["current"]["mgdl"], 175)
        cache = json.loads(L.cache_path().read_text(encoding="utf-8"))
        self.assertEqual(cache["current"]["mgdl"], 175)

    def test_later_fetch_accepts_server_correction_for_same_timestamp(self):
        self.write_config()
        self.prewrite_auth()
        values = iter([200.0, 175.0])

        def fake_request(
            opener, host, method, path, headers, payload=None, deadline=None
        ):
            if path == "/llu/connections":
                return {"status": 0, "data": [connection()]}
            mgdl = next(values)
            return {
                "status": 0,
                "data": {
                    "connection": connection(ts=NOW - 60, mgdl=mgdl),
                    "graphData": [point(NOW - 60, mgdl)],
                },
            }

        with mock.patch.object(L, "request_json", side_effect=fake_request):
            first = self.run_fetch()
            second = self.run_fetch()
        self.assertEqual(first["current"]["mgdl"], 200)
        self.assertEqual(second["current"]["mgdl"], 175)
        cache = json.loads(L.cache_path().read_text(encoding="utf-8"))
        self.assertEqual(cache["current"]["mgdl"], 175)

    def test_stale_fetch_does_not_overwrite_newer_auth_or_cookies(self):
        self.write_config()
        self.prewrite_auth("token-old", obtained_at=1)
        graph_a_entered = threading.Event()
        release_a = threading.Event()
        logins = []
        calls = []

        def fake_request(
            opener, host, method, path, headers, payload=None, deadline=None
        ):
            name = threading.current_thread().name
            auth = headers.get("Authorization")
            calls.append((name, path, auth))
            if path == "/llu/auth/login":
                logins.append(name)
                return login_token("token-new")
            if path == "/llu/connections":
                if name == "B" and auth == "Bearer token-old":
                    return {"status": 401}
                return {"status": 0, "data": [connection()]}
            if path.endswith("/graph"):
                if name == "A":
                    graph_a_entered.set()
                    release_a.wait(5)
                    ts, mgdl = NOW - 300, 140.0
                else:
                    ts, mgdl = NOW - 60, 112.0
                return {
                    "status": 0,
                    "data": {
                        "connection": connection(ts=ts, mgdl=mgdl),
                        "graphData": [point(ts, mgdl)],
                    },
                }
            raise AssertionError(path)

        with mock.patch.object(L, "request_json", side_effect=fake_request):
            thread_a, result_a = self.start_fetch("A")
            self.assertTrue(graph_a_entered.wait(2))
            thread_b, result_b = self.start_fetch("B")
            thread_b.join(5)
            self.assertEqual(result_b["value"]["current"]["mgdl"], 112)
            self.assertEqual(logins, ["B"])
            release_a.set()
            thread_a.join(5)
        auth = json.loads(L.auth_path().read_text(encoding="utf-8"))
        self.assertEqual(auth["token"], "token-new")
        self.assertEqual(auth["sessionId"], SESSION)
        self.assertEqual(L.cookie_path().read_text(encoding="utf-8"), "B")
        self.assertEqual(result_a["value"]["current"]["mgdl"], 112)
        cache = json.loads(L.cache_path().read_text(encoding="utf-8"))
        self.assertEqual(cache["current"]["mgdl"], 112)

    def test_late_401_does_not_delete_newer_token_or_log_in_again(self):
        self.write_config()
        self.prewrite_auth("token-old", obtained_at=1)
        a_graph_entered = threading.Event()
        release_a = threading.Event()
        logins = []
        graph_tokens = []

        def fake_request(
            opener, host, method, path, headers, payload=None, deadline=None
        ):
            name = threading.current_thread().name
            auth = headers.get("Authorization")
            if path == "/llu/auth/login":
                logins.append(name)
                return login_token("token-new")
            if path == "/llu/connections":
                if name == "B" and auth == "Bearer token-old":
                    return {"status": 401}
                return {"status": 0, "data": [connection()]}
            if path.endswith("/graph"):
                graph_tokens.append(auth)
                if name == "A" and auth == "Bearer token-old":
                    a_graph_entered.set()
                    release_a.wait(5)
                    return {"status": 401}
                return {
                    "status": 0,
                    "data": {
                        "connection": connection(),
                        "graphData": [point(NOW - 60, 112)],
                    },
                }
            raise AssertionError(path)

        with mock.patch.object(L, "request_json", side_effect=fake_request):
            thread_a, result_a = self.start_fetch("A")
            self.assertTrue(a_graph_entered.wait(2))
            thread_b, result_b = self.start_fetch("B")
            thread_b.join(5)
            self.assertEqual(result_b["value"]["current"]["mgdl"], 112)
            release_a.set()
            thread_a.join(5)
        self.assertNotIsInstance(result_a["value"], Exception)
        self.assertEqual(result_a["value"]["current"]["mgdl"], 112)
        self.assertEqual(logins, ["B"])
        auth = json.loads(L.auth_path().read_text(encoding="utf-8"))
        self.assertEqual(auth["token"], "token-new")
        self.assertIn("Bearer token-new", graph_tokens)

    def test_parallel_reauth_is_single_flight(self):
        self.write_config()
        self.prewrite_auth("token-old", obtained_at=1)
        barrier = threading.Barrier(2)
        logins = []
        lock = threading.Lock()

        def fake_request(
            opener, host, method, path, headers, payload=None, deadline=None
        ):
            auth = headers.get("Authorization")
            if path == "/llu/auth/login":
                with lock:
                    logins.append(threading.current_thread().name)
                time.sleep(0.05)
                return login_token("token-new")
            if path == "/llu/connections":
                if auth == "Bearer token-old":
                    try:
                        barrier.wait(2)
                    except threading.BrokenBarrierError:
                        pass
                    return {"status": 401}
                return {"status": 0, "data": [connection()]}
            if path.endswith("/graph"):
                return {
                    "status": 0,
                    "data": {
                        "connection": connection(),
                        "graphData": [point(NOW - 60, 112)],
                    },
                }
            raise AssertionError(path)

        with mock.patch.object(L, "request_json", side_effect=fake_request):
            ta, ra = self.start_fetch("A")
            tb, rb = self.start_fetch("B")
            ta.join(5)
            tb.join(5)
        self.assertFalse(ta.is_alive())
        self.assertFalse(tb.is_alive())
        self.assertNotIsInstance(ra["value"], Exception, ra["value"])
        self.assertNotIsInstance(rb["value"], Exception, rb["value"])
        self.assertEqual(len(logins), 1)
        auth = json.loads(L.auth_path().read_text(encoding="utf-8"))
        self.assertEqual(auth["token"], "token-new")


class SessionIsolationTests(ReliabilityBase):
    def test_aba_logout_and_identical_recredentials_do_not_accept_old_fetch(self):
        self.write_config()
        login_entered = threading.Event()
        release_login = threading.Event()

        def fake_request(
            opener, host, method, path, headers, payload=None, deadline=None
        ):
            if path == "/llu/auth/login":
                login_entered.set()
                release_login.wait(5)
                return login_token("token-old")
            return {"status": 0, "data": [connection()]}

        with mock.patch.object(L, "request_json", side_effect=fake_request):
            thread, result = self.start_fetch("old")
            self.assertTrue(login_entered.wait(2))
            old_session = json.loads(self.creds.read_text())["sessionId"]
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(L.cmd_logout(), 0)
            self.assertEqual(json.loads(out.getvalue()), {"ok": True})
            self.assertFalse(self.creds.exists())
            self.save_payload()
            saved = json.loads(self.creds.read_text())
            self.assertNotEqual(saved["sessionId"], old_session)
            release_login.set()
            thread.join(5)
        self.assertIsInstance(result["value"], L.ApiError)
        self.assertEqual(result["value"].code, "auth")
        self.assertFalse(L.cache_path().exists())
        auth = json.loads(L.auth_path().read_text(encoding="utf-8"))
        self.assertEqual(auth["token"], "verified-token")
        self.assertEqual(auth["sessionId"], saved["sessionId"])
        self.assertTrue(L.cookie_path().exists())
        self.assertEqual(
            json.loads(self.creds.read_text())["sessionId"], saved["sessionId"]
        )

    def test_credentials_changes_during_fetch_abort_stale_result(self):
        cases = [
            ({"password": "new-password"}, "auth"),
            ({"patientId": "patient-b"}, "auth"),
            ({"region": "RU"}, "auth"),
        ]
        for index, (change, expected) in enumerate(cases):
            with self.subTest(change=change):
                case_base = Path(self.tmp.name) / ("case%d" % index)
                state = case_base / "state"
                creds = case_base / "config" / "librelink-up.json"
                creds.parent.mkdir(parents=True)
                env = mock.patch.dict(
                    os.environ,
                    {
                        "LIBRELINK_UP_CONFIG": str(creds),
                        "LIBRELINK_UP_STATE_DIR": str(state),
                    },
                )
                env.start()
                try:
                    self.creds = creds
                    self.state = state
                    self.write_config()
                    self.prewrite_auth()
                    graph_entered = threading.Event()
                    release_graph = threading.Event()

                    def fake_request(
                        opener,
                        host,
                        method,
                        path,
                        headers,
                        payload=None,
                        deadline=None,
                    ):
                        if path == "/llu/connections":
                            return {"status": 0, "data": [connection()]}
                        if path.endswith("/graph"):
                            graph_entered.set()
                            release_graph.wait(5)
                            return {
                                "status": 0,
                                "data": {
                                    "connection": connection(),
                                    "graphData": [point(NOW - 60, 112)],
                                },
                            }
                        raise AssertionError(path)

                    with mock.patch.object(L, "request_json", side_effect=fake_request):
                        thread, result = self.start_fetch("old")
                        self.assertTrue(graph_entered.wait(2))
                        payload = {
                            "email": "user@example.com",
                            "password": "pw",
                            "region": "EU",
                            "patientId": "",
                        }
                        payload.update(change)
                        with (
                            mock.patch.object(L, "login", return_value=verified_auth()),
                            L.fetch_lock(),
                        ):
                            self.assertEqual(
                                L.save_credentials_from_payload(payload),
                                {"ok": True},
                            )
                        release_graph.set()
                        thread.join(5)
                    self.assertIsInstance(result["value"], L.ApiError)
                    self.assertEqual(result["value"].code, expected)
                    self.assertFalse(L.cache_path().exists())
                    saved = json.loads(self.creds.read_text(encoding="utf-8"))
                    auth = json.loads(L.auth_path().read_text(encoding="utf-8"))
                    self.assertEqual(auth["token"], "verified-token")
                    self.assertEqual(auth["sessionId"], saved["sessionId"])
                    self.assertTrue(L.cookie_path().exists())
                finally:
                    env.stop()

    def test_logout_during_connections_and_graph_prevents_stale_state(self):
        for stage in ("connections", "graph"):
            with self.subTest(stage=stage):
                case_base = Path(self.tmp.name) / ("logout-" + stage)
                state = case_base / "state"
                creds = case_base / "config" / "librelink-up.json"
                creds.parent.mkdir(parents=True)
                env = mock.patch.dict(
                    os.environ,
                    {
                        "LIBRELINK_UP_CONFIG": str(creds),
                        "LIBRELINK_UP_STATE_DIR": str(state),
                    },
                )
                env.start()
                try:
                    self.creds = creds
                    self.state = state
                    self.write_config()
                    self.prewrite_auth()
                    entered = threading.Event()
                    release = threading.Event()
                    calls = []

                    def fake_request(
                        opener,
                        host,
                        method,
                        path,
                        headers,
                        payload=None,
                        deadline=None,
                    ):
                        calls.append(path)
                        if (stage == "connections" and path == "/llu/connections") or (
                            stage == "graph" and path.endswith("/graph")
                        ):
                            entered.set()
                            release.wait(5)
                        if path == "/llu/connections":
                            return {"status": 0, "data": [connection()]}
                        return {
                            "status": 0,
                            "data": {
                                "connection": connection(),
                                "graphData": [point(NOW - 60, 112)],
                            },
                        }

                    with mock.patch.object(L, "request_json", side_effect=fake_request):
                        thread, result = self.start_fetch("old")
                        self.assertTrue(entered.wait(2))
                        out = io.StringIO()
                        with redirect_stdout(out):
                            self.assertEqual(L.cmd_logout(), 0)
                        self.assertEqual(json.loads(out.getvalue()), {"ok": True})
                        release.set()
                        thread.join(5)
                    self.assertIsInstance(result["value"], L.ApiError)
                    self.assertIn(result["value"].code, ("missing_credentials", "auth"))
                    self.assertFalse(L.cache_path().exists())
                    self.assertFalse(L.auth_path().exists())
                    self.assertFalse(L.cookie_path().exists())
                    if stage == "connections":
                        self.assertNotIn(
                            "/llu/connections/" + PATIENT + "/graph", calls
                        )
                finally:
                    env.stop()


class DeadlineAndLockReliabilityTests(ReliabilityBase):
    def test_lock_sleep_is_bounded_by_remaining_deadline(self):
        self.state.mkdir(parents=True, exist_ok=True)
        fd = os.open(L.lock_path(), os.O_CREAT | os.O_RDWR, 0o600)
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            started = time.monotonic()
            with (
                mock.patch.object(L, "LOCK_POLL_SECONDS", 10.0),
                mock.patch.object(L.time, "monotonic", wraps=time.monotonic),
            ):
                with self.assertRaises(L.ApiError) as ctx:
                    with L.fetch_lock(
                        wait_seconds=10.0, deadline=time.monotonic() + 0.08
                    ):
                        pass
            elapsed = time.monotonic() - started
            self.assertEqual(ctx.exception.code, "busy")
            self.assertLess(elapsed, 0.5)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def test_lock_acquired_after_deadline_is_rejected(self):
        values = iter([100.0, 100.0, 100.02])
        with mock.patch.object(L.time, "monotonic", side_effect=lambda: next(values)):
            with self.assertRaises(L.ApiError) as ctx:
                with L.fetch_lock(wait_seconds=0.01, deadline=100.01):
                    self.fail("critical section ran after the deadline")
        self.assertEqual(ctx.exception.code, "busy")
        # The lock was released on the failed path.
        with L.fetch_lock(wait_seconds=0.1):
            pass

    def test_lock_errors_fail_closed(self):
        for error in (
            OSError(errno.ENOLCK, "no locks"),
            PermissionError(errno.EACCES, "denied"),
            OSError(errno.EROFS, "read-only"),
        ):
            with self.subTest(error=error):
                with mock.patch.object(L.os, "open", side_effect=error):
                    ran = False
                    with self.assertRaises(L.ApiError) as ctx:
                        with L.fetch_lock(wait_seconds=0.1):
                            ran = True
                    self.assertEqual(ctx.exception.code, "unexpected")
                    self.assertFalse(ran)
        real_flock = __import__("fcntl").flock
        with mock.patch.object(
            L.fcntl, "flock", side_effect=OSError(errno.ENOLCK, "no locks")
        ):
            with self.assertRaises(L.ApiError) as ctx:
                with L.fetch_lock(wait_seconds=0.1):
                    self.fail("critical section ran without a lock")
        self.assertEqual(ctx.exception.code, "unexpected")

    def test_error_cache_is_not_written_after_deadline(self):
        L.write_error_cache("network", deadline=time.monotonic() - 1)
        self.assertFalse(L.cache_path().exists())

        clock = iter([100.0, 200.0])
        with (
            mock.patch.object(L, "build_snapshot", side_effect=L.ApiError("network")),
            mock.patch.object(L.time, "monotonic", side_effect=lambda: next(clock)),
            redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(L.cmd_fetch(), 0)
        self.assertEqual(
            json.loads(out.getvalue()), {"ok": False, "errorCode": "network"}
        )
        self.assertFalse(L.cache_path().exists())

    def test_atomic_write_cleans_temp_file_on_failure(self):
        L.atomic_write(self.creds, "old")
        with mock.patch.object(L.os, "replace", side_effect=OSError(errno.EIO, "io")):
            with self.assertRaises(OSError):
                L.atomic_write(self.creds, "new")
        self.assertEqual(self.creds.read_text(encoding="utf-8"), "old")
        leftovers = [
            p.name for p in self.creds.parent.iterdir() if p.name != self.creds.name
        ]
        self.assertEqual(leftovers, [])

    def test_save_cookies_cleans_temp_and_reports_failure(self):
        jar = mock.Mock()
        jar.save.side_effect = OSError(errno.ENOSPC, "full")
        with mock.patch.object(L, "save_cookies", self.original_save_cookies):
            with self.assertRaises(OSError):
                L.save_cookies(jar, L.cookie_path())
        self.assertFalse(L.cookie_path().exists())
        leftovers = list(self.state.iterdir()) if self.state.exists() else []
        self.assertEqual(leftovers, [])


class FileSafetyReliabilityTests(ReliabilityBase):
    def test_logout_reports_permission_errors_and_preserves_unrelated_files(self):
        self.write_config()
        self.prewrite_auth()
        L.atomic_write(L.cache_path(), '{"ok":true,"old":1}')
        self.state.mkdir(parents=True, exist_ok=True)
        keep_similar = self.state / ".librelink-up-auth.json.backup"
        keep_similar.write_text("keep", encoding="utf-8")
        keep_other = self.state / ".librelink-up-notes.txt"
        keep_other.write_text("keep", encoding="utf-8")
        temp = self.state / ".librelink-up-auth.json.tmp-old"
        temp.write_text("secret", encoding="utf-8")
        real_unlink = Path.unlink

        def flaky_unlink(path, *args, **kwargs):
            if path == L.cache_path():
                raise PermissionError("denied")
            return real_unlink(path, *args, **kwargs)

        out = io.StringIO()
        with mock.patch.object(Path, "unlink", flaky_unlink):
            with redirect_stdout(out):
                self.assertEqual(L.cmd_logout(), 0)
        self.assertEqual(
            json.loads(out.getvalue()), {"ok": False, "errorCode": "unexpected"}
        )
        self.assertFalse(self.creds.exists())
        self.assertTrue(keep_similar.exists())
        self.assertTrue(keep_other.exists())
        self.assertFalse(temp.exists())
        self.assertTrue(L.cache_path().exists())

    def test_save_credentials_reports_cleanup_failure_without_new_config(self):
        before = self.write_config()
        self.prewrite_auth()
        real_unlink = Path.unlink

        def flaky_unlink(path, *args, **kwargs):
            if path == L.cache_path():
                raise PermissionError("denied")
            return real_unlink(path, *args, **kwargs)

        payload = {
            "email": "new@example.com",
            "password": "new-pw",
            "region": "RU",
            "patientId": "",
        }
        out = io.StringIO()
        with (
            mock.patch.object(L, "login", return_value=verified_auth()),
            mock.patch.object(Path, "unlink", flaky_unlink),
            mock.patch("sys.stdin", io.StringIO(json.dumps(payload) + "\n")),
            redirect_stdout(out),
        ):
            self.assertEqual(L.cmd_save_credentials(), 0)
        self.assertEqual(
            json.loads(out.getvalue()), {"ok": False, "errorCode": "save_failed"}
        )
        saved = json.loads(self.creds.read_text(encoding="utf-8"))
        self.assertEqual(saved["sessionId"], before["sessionId"])
        self.assertEqual(saved["email"], before["email"])

    def test_stress_all_completion_permutations_for_three_fetches(self):
        self.write_config()
        self.prewrite_auth()
        for round_index, order in enumerate(itertools.permutations(range(3))):
            entered = [threading.Event() for _ in range(3)]
            release = [threading.Event() for _ in range(3)]
            base_value = 200.0 + round_index * 10.0

            def fake_request(
                opener,
                host,
                method,
                path,
                headers,
                payload=None,
                deadline=None,
                entered=entered,
                release=release,
                base_value=base_value,
            ):
                name = threading.current_thread().name
                index = int(name[1:])
                if path == "/llu/connections":
                    return {"status": 0, "data": [connection()]}
                entered[index].set()
                release[index].wait(5)
                mgdl = base_value + index
                return {
                    "status": 0,
                    "data": {
                        "connection": connection(ts=NOW - 60, mgdl=mgdl),
                        "graphData": [point(NOW - 60, mgdl)],
                    },
                }

            with mock.patch.object(L, "request_json", side_effect=fake_request):
                threads = []
                for index in range(3):
                    result = {}

                    def target(idx=index, res=result):
                        res["value"] = self.run_fetch()

                    thread = threading.Thread(target=target, name="T%d" % index)
                    thread.start()
                    threads.append(thread)
                    self.assertTrue(entered[index].wait(2))
                for index in order:
                    release[index].set()
                for thread in threads:
                    thread.join(5)
                    self.assertFalse(thread.is_alive())
            cache = json.loads(L.cache_path().read_text(encoding="utf-8"))
            self.assertEqual(cache["current"]["mgdl"], base_value + 2, order)


class StressAndEdgeTests(ReliabilityBase):
    def test_stress_reverse_completion_preserves_newest_sequence(self):
        self.write_config()
        self.prewrite_auth()
        count = 12
        for round_index, release_order in enumerate(
            (
                list(range(count - 1, -1, -1)),
                [i for i in list(range(1, count, 2)) + list(range(0, count, 2))],
            )
        ):
            entered = [threading.Event() for _ in range(count)]
            release = [threading.Event() for _ in range(count)]
            base_value = 100.0 + round_index * 100.0

            def fake_request(
                opener,
                host,
                method,
                path,
                headers,
                payload=None,
                deadline=None,
                entered=entered,
                release=release,
                base_value=base_value,
            ):
                name = threading.current_thread().name
                index = int(name[1:])
                if path == "/llu/connections":
                    return {"status": 0, "data": [connection()]}
                if path.endswith("/graph"):
                    entered[index].set()
                    release[index].wait(5)
                    mgdl = base_value + index
                    return {
                        "status": 0,
                        "data": {
                            "connection": connection(ts=NOW - 60, mgdl=mgdl),
                            "graphData": [point(NOW - 60, mgdl)],
                        },
                    }
                raise AssertionError(path)

            with mock.patch.object(L, "request_json", side_effect=fake_request):
                threads = []
                results = {}
                for index in range(count):
                    result = {}

                    def target(idx=index, res=result):
                        res["value"] = self.run_fetch()

                    thread = threading.Thread(target=target, name="T%d" % index)
                    thread.start()
                    threads.append(thread)
                    # Wait until this fetch has allocated its ordinal and is
                    # blocked in the graph request before starting the next.
                    self.assertTrue(entered[index].wait(2))
                for index in release_order:
                    release[index].set()
                for thread in threads:
                    thread.join(5)
                    self.assertFalse(thread.is_alive())
            expected = base_value + count - 1
            cache = json.loads(L.cache_path().read_text(encoding="utf-8"))
            self.assertEqual(cache["current"]["mgdl"], expected, release_order)
            self.assertEqual(cache["_fetchSeq"], (round_index + 1) * count)

    def test_logout_during_login_does_not_restore_auth(self):
        self.write_config()
        entered = threading.Event()
        release = threading.Event()

        def fake_request(
            opener, host, method, path, headers, payload=None, deadline=None
        ):
            if path == "/llu/auth/login":
                entered.set()
                release.wait(5)
                return login_token("token-old")
            return {"status": 0, "data": [connection()]}

        with mock.patch.object(L, "request_json", side_effect=fake_request):
            thread, result = self.start_fetch("old")
            self.assertTrue(entered.wait(2))
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(L.cmd_logout(), 0)
            self.assertEqual(json.loads(out.getvalue()), {"ok": True})
            release.set()
            thread.join(5)
        self.assertIsInstance(result["value"], L.ApiError)
        self.assertEqual(result["value"].code, "missing_credentials")
        self.assertFalse(self.creds.exists())
        self.assertFalse(L.auth_path().exists())
        self.assertFalse(L.cookie_path().exists())
        self.assertFalse(L.cache_path().exists())

    def test_failed_relogin_keeps_last_good_cache_but_clears_bad_auth(self):
        self.write_config()
        self.prewrite_auth("token-old", obtained_at=1)
        L.atomic_write(L.cache_path(), '{"ok":true,"keep":1}')

        def fake_request(
            opener, host, method, path, headers, payload=None, deadline=None
        ):
            if path == "/llu/auth/login":
                return {"status": 2}
            return {"status": 401}

        out = io.StringIO()
        with (
            mock.patch.object(L, "request_json", side_effect=fake_request),
            redirect_stdout(out),
        ):
            self.assertEqual(L.cmd_fetch(), 0)
        self.assertEqual(
            json.loads(out.getvalue()), {"ok": False, "errorCode": "bad_credentials"}
        )
        self.assertFalse(L.auth_path().exists())
        self.assertFalse(L.cookie_path().exists())
        self.assertEqual(
            L.cache_path().read_text(encoding="utf-8"), '{"ok":true,"keep":1}'
        )

    def test_legacy_config_and_auth_are_migrated_to_a_session_id(self):
        self.write_config(session_id=None)
        L.write_auth(
            L.auth_path(),
            {
                "token": "legacy-token",
                "userId": "user-123",
                "expires": NOW + 7200,
                "host": L.DEFAULT_HOST,
            },
            L.email_hash("user@example.com"),
        )
        calls = []

        def fake_request(
            opener, host, method, path, headers, payload=None, deadline=None
        ):
            calls.append((path, headers.get("Authorization")))
            if path == "/llu/connections":
                return {"status": 0, "data": [connection()]}
            return {
                "status": 0,
                "data": {
                    "connection": connection(),
                    "graphData": [point(NOW - 60, 112)],
                },
            }

        with mock.patch.object(L, "request_json", side_effect=fake_request):
            result = self.run_fetch()
        self.assertNotIsInstance(result, Exception, result)
        self.assertTrue(all(token == "Bearer legacy-token" for _, token in calls))
        saved = json.loads(self.creds.read_text(encoding="utf-8"))
        self.assertRegex(saved["sessionId"], r"^[0-9a-f]{32}$")
        auth = json.loads(L.auth_path().read_text(encoding="utf-8"))
        self.assertEqual(auth["sessionId"], saved["sessionId"])
        self.assertEqual(stat.S_IMODE(L.meta_path().stat().st_mode), 0o600)

    def test_credentials_change_in_other_process_is_detected_before_graph(self):
        self.write_config()
        self.prewrite_auth()
        conn_entered = threading.Event()
        release_conn = threading.Event()
        graph_called = threading.Event()

        def fake_request(
            opener, host, method, path, headers, payload=None, deadline=None
        ):
            if path == "/llu/connections":
                conn_entered.set()
                release_conn.wait(5)
                return {"status": 0, "data": [connection()]}
            graph_called.set()
            return {"status": 0, "data": {"connection": connection(), "graphData": []}}

        with mock.patch.object(L, "request_json", side_effect=fake_request):
            thread, result = self.start_fetch("old")
            self.assertTrue(conn_entered.wait(2))
            self.save_payload(password="new-password")
            release_conn.set()
            thread.join(5)
        self.assertIsInstance(result["value"], L.ApiError)
        self.assertEqual(result["value"].code, "auth")
        self.assertFalse(graph_called.is_set())


class ReviewRegressionTests(ReliabilityBase):
    def test_same_token_value_with_newer_issue_time_is_not_deleted_by_late_401(self):
        self.write_config()
        self.prewrite_auth("token-same", obtained_at=1)
        a_entered = threading.Event()
        release_a = threading.Event()
        logins = []

        def fake_request(
            opener, host, method, path, headers, payload=None, deadline=None
        ):
            name = threading.current_thread().name
            auth = headers.get("Authorization")
            if path == "/llu/auth/login":
                logins.append(name)
                return login_token("token-same")
            if path == "/llu/connections":
                if name == "B" and auth == "Bearer token-same":
                    # The stored token is stale even though the string value
                    # will be reused by the next login.
                    return {"status": 0, "data": [connection()]}
                return {"status": 0, "data": [connection()]}
            if path.endswith("/graph"):
                if name == "A" and not a_entered.is_set():
                    a_entered.set()
                    release_a.wait(5)
                    return {"status": 401}
                return {
                    "status": 0,
                    "data": {
                        "connection": connection(),
                        "graphData": [point(NOW - 60, 112)],
                    },
                }
            raise AssertionError(path)

        # Make B force a re-login while A is still in its graph request.
        b_connections = {"count": 0}

        def routed(opener, host, method, path, headers, payload=None, deadline=None):
            name = threading.current_thread().name
            if path == "/llu/connections" and name == "A":
                return {"status": 0, "data": [connection()]}
            if path == "/llu/connections" and name == "B":
                b_connections["count"] += 1
                if b_connections["count"] == 1:
                    return {"status": 401}
                return {"status": 0, "data": [connection()]}
            if (
                path.endswith("/graph")
                and name == "A"
                and headers.get("Authorization") == "Bearer token-same"
                and not a_entered.is_set()
            ):
                # First attempt for A got 401 after B committed a newer login.
                a_entered.set()
                release_a.wait(5)
                return {"status": 401}
            return fake_request(opener, host, method, path, headers, payload, deadline)

        with mock.patch.object(L, "request_json", side_effect=routed):
            thread_a, result_a = self.start_fetch("A")
            self.assertTrue(a_entered.wait(2))
            thread_b, result_b = self.start_fetch("B")
            thread_b.join(5)
            self.assertNotIsInstance(result_b["value"], Exception, result_b["value"])
            release_a.set()
            thread_a.join(5)
        self.assertNotIsInstance(result_a["value"], Exception, result_a["value"])
        self.assertEqual(logins, ["B"])
        auth = json.loads(L.auth_path().read_text(encoding="utf-8"))
        self.assertEqual(auth["token"], "token-same")
        self.assertGreater(auth["obtainedAt"], 1)
        self.assertTrue(L.cookie_path().exists())

    def test_corrupt_future_timestamp_cache_is_replaced(self):
        self.write_config()
        self.prewrite_auth()
        bad_cache = {
            "ok": True,
            "fetchedAt": NOW,
            "patient": {"name": "Anna", "patientId": PATIENT},
            "current": {
                "mgdl": 112.0,
                "trendArrow": 3,
                "timestamp": 4102444800,
                "isHigh": False,
                "isLow": False,
            },
            "targetLowMgdl": 70,
            "targetHighMgdl": 180,
            "graph": [],
            "_sessionId": SESSION,
            "_fetchSeq": 999,
        }
        L.atomic_write(L.cache_path(), json.dumps(bad_cache))

        def fake_request(
            opener, host, method, path, headers, payload=None, deadline=None
        ):
            if path == "/llu/connections":
                return {"status": 0, "data": [connection()]}
            return {
                "status": 0,
                "data": {
                    "connection": connection(),
                    "graphData": [point(NOW - 60, 112)],
                },
            }

        with mock.patch.object(L, "request_json", side_effect=fake_request):
            result = self.run_fetch()
        self.assertNotIsInstance(result, Exception, result)
        self.assertEqual(result["current"]["timestamp"], NOW - 60)
        cache = json.loads(L.cache_path().read_text(encoding="utf-8"))
        self.assertEqual(cache["current"]["timestamp"], NOW - 60)

    def test_failed_credentials_write_restores_old_account_state(self):
        self.write_config()
        self.prewrite_auth("old-token", obtained_at=1)
        L.atomic_write(L.cache_path(), '{"ok":true,"old":1}')
        L.atomic_write(L.alert_path(), '{"lastAlertAt":123}')
        L.atomic_write(L.error_state_path(), '{"ok":false,"errorCode":"network"}')
        real_atomic_write = L.atomic_write

        def fail_config(path, text):
            if path == self.creds:
                raise OSError(errno.ENOSPC, "full")
            return real_atomic_write(path, text)

        payload = {
            "email": "new@example.com",
            "password": "new-pw",
            "region": "RU",
            "patientId": "",
        }
        out = io.StringIO()
        old_config = self.creds.read_text(encoding="utf-8")
        with (
            mock.patch.object(L, "login", return_value=verified_auth()),
            mock.patch.object(L, "atomic_write", side_effect=fail_config),
            mock.patch("sys.stdin", io.StringIO(json.dumps(payload) + "\n")),
            redirect_stdout(out),
        ):
            self.assertEqual(L.cmd_save_credentials(), 0)
        self.assertEqual(
            json.loads(out.getvalue()), {"ok": False, "errorCode": "save_failed"}
        )
        self.assertEqual(self.creds.read_text(encoding="utf-8"), old_config)
        self.assertEqual(
            json.loads(L.auth_path().read_text(encoding="utf-8"))["token"],
            "old-token",
        )
        self.assertEqual(
            L.cache_path().read_text(encoding="utf-8"), '{"ok":true,"old":1}'
        )
        self.assertEqual(
            L.alert_path().read_text(encoding="utf-8"), '{"lastAlertAt":123}'
        )
        self.assertEqual(
            L.error_state_path().read_text(encoding="utf-8"),
            '{"ok":false,"errorCode":"network"}',
        )

    def test_legacy_temp_files_are_cleaned_without_touching_similar_names(self):
        self.state.mkdir(parents=True, exist_ok=True)
        legacy = self.state / ".librelink-up-auth.json.ab12cd34"
        legacy.write_text("secret", encoding="utf-8")
        backup = self.state / ".librelink-up-auth.json.backup"
        backup.write_text("keep", encoding="utf-8")
        mine = self.state / ".librelink-up-auth.json.tmp-abc"
        mine.write_text("secret", encoding="utf-8")
        L.clear_account_state()
        self.assertFalse(legacy.exists())
        self.assertFalse(mine.exists())
        self.assertTrue(backup.exists())


class RefreshErrorStateTests(ReliabilityBase):
    def fake_success(
        self, opener, host, method, path, headers, payload=None, deadline=None
    ):
        if path == "/llu/connections":
            return {"status": 0, "data": [connection()]}
        if path.endswith("/graph"):
            return {
                "status": 0,
                "data": {
                    "connection": connection(),
                    "graphData": [point(NOW - 60, 112)],
                },
            }
        raise AssertionError(path)

    def fetch_cli(self, request):
        out = io.StringIO()
        with (
            mock.patch.object(L, "request_json", side_effect=request),
            redirect_stdout(out),
        ):
            self.assertEqual(L.cmd_fetch(), 0)
        return json.loads(out.getvalue())

    def test_refresh_error_with_good_cache_is_separate_and_success_clears_it(self):
        self.write_config()
        self.prewrite_auth()
        self.assertTrue(self.fetch_cli(self.fake_success)["ok"])
        cache_before = L.cache_path().read_text(encoding="utf-8")
        cache = json.loads(cache_before)
        self.assertEqual(
            self.fetch_cli(L.ApiError("network")),
            {"ok": False, "errorCode": "network"},
        )
        self.assertEqual(L.cache_path().read_text(encoding="utf-8"), cache_before)
        error_path = L.error_state_path()
        self.assertEqual(
            json.loads(error_path.read_text(encoding="utf-8")),
            {
                "ok": False,
                "errorCode": "network",
                "attemptedAt": NOW,
                "attemptSeq": 2,
                "sessionId": cache["_sessionId"],
            },
        )
        self.assertEqual(stat.S_IMODE(error_path.stat().st_mode), 0o600)

        self.assertTrue(self.fetch_cli(self.fake_success)["ok"])
        self.assertFalse(error_path.exists())

    def test_error_publication_checks_fingerprint_and_removes_stale_error(self):
        self.write_config()
        L.write_error_cache("network", expected_fingerprint="stale")
        self.assertFalse(L.error_state_path().exists())
        self.assertFalse(L.cache_path().exists())

        L.atomic_write(L.error_state_path(), '{"ok":false,"errorCode":"old"}')
        L.write_error_cache(
            "bad_credentials",
            expected_fingerprint=L.current_config_fingerprint(),
        )
        self.assertFalse(L.error_state_path().exists())
        self.assertEqual(
            json.loads(L.cache_path().read_text(encoding="utf-8")),
            {"ok": False, "errorCode": "bad_credentials"},
        )

    def test_newer_error_attempt_wins_over_older_attempt(self):
        self.write_config()
        self.prewrite_auth()
        self.assertTrue(self.fetch_cli(self.fake_success)["ok"])
        fingerprint = L.current_config_fingerprint()
        error_path = L.error_state_path()
        L.write_error_cache(
            "rate_limited",
            expected_fingerprint=fingerprint,
            attempt_seq=7,
            attempt_started_at=NOW + 10,
        )
        first = json.loads(error_path.read_text(encoding="utf-8"))
        self.assertEqual(first["errorCode"], "rate_limited")
        self.assertEqual(first["attemptSeq"], 7)
        self.assertEqual(first["attemptedAt"], NOW + 10)

        L.write_error_cache(
            "network",
            expected_fingerprint=fingerprint,
            attempt_seq=6,
            attempt_started_at=NOW + 5,
        )
        self.assertEqual(
            json.loads(error_path.read_text(encoding="utf-8")), first
        )
        L.write_error_cache(
            "auth",
            expected_fingerprint=fingerprint,
            attempt_seq=8,
            attempt_started_at=NOW + 20,
        )
        latest = json.loads(error_path.read_text(encoding="utf-8"))
        self.assertEqual(latest["errorCode"], "auth")
        self.assertEqual(latest["attemptSeq"], 8)

    def test_unsequenced_error_is_not_published_over_good_cache(self):
        self.write_config()
        self.prewrite_auth()
        self.assertTrue(self.fetch_cli(self.fake_success)["ok"])
        fingerprint = L.current_config_fingerprint()
        L.write_error_cache("busy", expected_fingerprint=fingerprint)
        self.assertFalse(L.error_state_path().exists())
        L.write_error_cache(
            "missing_credentials", expected_fingerprint=fingerprint
        )
        error = json.loads(L.error_state_path().read_text(encoding="utf-8"))
        self.assertFalse(error["ok"])
        self.assertEqual(error["errorCode"], "missing_credentials")
        self.assertEqual(error["attemptedAt"], NOW)

    def test_binary_and_oversized_cookie_files_are_ignored(self):
        self.write_config()
        path = L.cookie_path()
        L.state_dir().mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\xff\xfe\x00bad")
        target = L.http.cookiejar.MozillaCookieJar(str(path))
        self.assertFalse(L._replace_cookie_jar_from_file(target, path))
        self.assertEqual(len(list(target)), 0)

        path.write_bytes(b"x" * (L.MAX_COOKIE_FILE_BYTES + 1))
        target = L.http.cookiejar.MozillaCookieJar(str(path))
        self.assertFalse(L._replace_cookie_jar_from_file(target, path))
        self.assertEqual(len(list(target)), 0)

    def test_stale_failed_fetch_does_not_publish_error_over_newer_cache(self):
        self.write_config()
        self.prewrite_auth()
        started = threading.Event()
        release = threading.Event()
        first_ident = [None]
        lock = threading.Lock()
        outputs = {}
        main_ident = threading.get_ident()

        def fake_request(
            opener, host, method, path, headers, payload=None, deadline=None
        ):
            if path == "/llu/connections":
                if first_ident[0] is None:
                    first_ident[0] = threading.get_ident()
                    started.set()
                    release.wait(5)
                    raise L.ApiError("network")
                return {"status": 0, "data": [connection()]}
            if path.endswith("/graph"):
                return {
                    "status": 0,
                    "data": {
                        "connection": connection(),
                        "graphData": [point(NOW - 60, 112)],
                    },
                }
            raise AssertionError(path)

        def record(value):
            with lock:
                outputs.setdefault(threading.get_ident(), []).append(value)

        thread_ident = {}

        def slow_failure():
            thread_ident["value"] = threading.get_ident()
            L.cmd_fetch()

        with (
            mock.patch.object(L, "request_json", side_effect=fake_request),
            mock.patch.object(L, "emit", side_effect=record),
        ):
            thread = threading.Thread(target=slow_failure)
            thread.start()
            self.assertTrue(started.wait(2))
            self.assertEqual(L.cmd_fetch(), 0)
            cache_before = L.cache_path().read_text(encoding="utf-8")
            release.set()
            thread.join(5)
            self.assertFalse(thread.is_alive())

        self.assertTrue(outputs[main_ident][0]["ok"])
        self.assertEqual(
            outputs[thread_ident["value"]][0],
            {"ok": False, "errorCode": "network"},
        )
        self.assertEqual(L.cache_path().read_text(encoding="utf-8"), cache_before)
        self.assertFalse(L.error_state_path().exists())


class AlertStateTests(ReliabilityBase):
    def payload(self, **overrides):
        data = {
            "sessionId": SESSION,
            "patientId": PATIENT,
            "readingTimestamp": NOW - 60,
            "status": "high",
            "nowMs": NOW * 1000,
            "expected": {
                "lastAlertAt": 0,
                "lastAlertedReadingAt": 0,
                "lastStatus": "",
                "lastPatientId": "",
                "lastSessionId": "",
            },
        }
        data.update(overrides)
        return data

    def test_claim_serializes_concurrent_attempts_and_checks_expected_state(self):
        self.write_config()
        payload = self.payload()
        barrier = threading.Barrier(8)
        results = [None] * 8

        def worker(index):
            barrier.wait(5)
            results[index] = L.claim_alert(payload)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
            self.assertFalse(thread.is_alive())
        claimed = [r for r in results if r.get("claimed")]
        self.assertEqual(len(claimed), 1)
        for result in results:
            self.assertTrue(result["ok"])
            if not result["claimed"]:
                self.assertEqual(result["reason"], "pending")
        state = json.loads(L.alert_path().read_text(encoding="utf-8"))
        self.assertEqual(state["pending"]["token"], claimed[0]["token"])
        self.assertEqual(stat.S_IMODE(L.alert_path().stat().st_mode), 0o600)

        # An expired lease can be reclaimed atomically using the same base state.
        expired = self.payload(nowMs=NOW * 1000 + L.ALERT_PENDING_LEASE_MS + 1)
        second = L.claim_alert(expired)
        self.assertTrue(second["claimed"])
        self.assertNotEqual(second["token"], claimed[0]["token"])

        # A caller with an outdated snapshot of the cooldown must not claim.
        conflict = L.claim_alert(
            self.payload(
                nowMs=NOW * 1000 + 2 * L.ALERT_PENDING_LEASE_MS + 2,
                expected={
                    "lastAlertAt": 5,
                    "lastAlertedReadingAt": 0,
                    "lastStatus": "",
                    "lastPatientId": "",
                    "lastSessionId": "",
                },
            )
        )
        self.assertFalse(conflict["claimed"])
        self.assertEqual(conflict["reason"], "conflict")
        self.assertIsNone(conflict["state"]["pending"])

    def test_delivery_result_commits_only_on_confirmed_success(self):
        self.write_config()
        base_now = NOW * 1000
        claim = L.claim_alert(self.payload(nowMs=base_now))
        token = claim["token"]

        wrong = L.record_alert_result(
            {
                "token": "f" * 32,
                "success": True,
                "exitCode": 0,
                "nowMs": base_now + 1000,
            }
        )
        self.assertFalse(wrong["applied"])
        self.assertEqual(wrong["reason"], "stale_token")

        failed = L.record_alert_result(
            {"token": token, "success": False, "exitCode": 7, "nowMs": base_now + 2000}
        )
        self.assertTrue(failed["applied"])
        state = failed["state"]
        self.assertIsNone(state["pending"])
        self.assertEqual(
            state["delivery"],
            {
                "status": "failed",
                "at": base_now + 2000,
                "exitCode": 7,
                "sessionId": SESSION,
                "patientId": PATIENT,
                "readingTimestamp": NOW - 60,
                "alertStatus": "high",
            },
        )
        self.assertEqual(state["lastAlertAt"], 0)
        self.assertEqual(state["lastAlertedReadingAt"], 0)
        self.assertEqual(state["lastStatus"], "")

        duplicate = L.claim_alert(
            self.payload(nowMs=base_now + 3000, readingTimestamp=NOW - 60)
        )
        self.assertFalse(duplicate["claimed"])
        self.assertEqual(duplicate["reason"], "delivery_failed")

        newer = L.claim_alert(
            self.payload(nowMs=base_now + 3000, readingTimestamp=NOW - 30)
        )
        self.assertTrue(newer["claimed"])
        delivered = L.record_alert_result(
            {
                "token": newer["token"],
                "success": True,
                "exitCode": 0,
                "nowMs": base_now + 4000,
            }
        )
        self.assertTrue(delivered["applied"])
        state = delivered["state"]
        self.assertIsNone(state["pending"])
        self.assertEqual(state["lastAlertAt"], base_now + 3000)
        self.assertEqual(state["lastAlertedReadingAt"], NOW - 30)
        self.assertEqual(state["lastStatus"], "high")
        self.assertEqual(state["lastPatientId"], PATIENT)
        self.assertEqual(state["lastSessionId"], SESSION)
        self.assertEqual(state["delivery"]["status"], "delivered")
        self.assertEqual(state["delivery"]["exitCode"], 0)

        stale_expected = L.claim_alert(
            self.payload(nowMs=base_now + 5000, readingTimestamp=NOW - 10)
        )
        self.assertFalse(stale_expected["claimed"])
        self.assertEqual(stale_expected["reason"], "conflict")
        updated_expected = L.claim_alert(
            self.payload(
                nowMs=base_now + 5000,
                readingTimestamp=NOW - 10,
                expected={
                    "lastAlertAt": base_now + 3000,
                    "lastAlertedReadingAt": NOW - 30,
                    "lastStatus": "high",
                    "lastPatientId": PATIENT,
                    "lastSessionId": SESSION,
                },
            )
        )
        self.assertTrue(updated_expected["claimed"])

    def test_claim_checks_session_ignores_corrupt_state_and_logout_clears_it(self):
        self.write_config()
        other = L.claim_alert(self.payload(sessionId="b" * 32))
        self.assertFalse(other["claimed"])
        self.assertEqual(other["reason"], "session_changed")
        self.assertFalse(L.alert_path().exists())

        L.state_dir().mkdir(parents=True, exist_ok=True)
        L.alert_path().write_text(
            json.dumps(
                {
                    "lastAlertAt": 0,
                    "lastAlertedReadingAt": 0,
                    "lastStatus": "",
                    "lastPatientId": "",
                    "lastSessionId": "",
                    "pending": {"token": "invalid"},
                }
            ),
            encoding="utf-8",
        )
        recovered = L.claim_alert(self.payload())
        self.assertTrue(recovered["claimed"])
        token = recovered["token"]

        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(L.cmd_logout(), 0)
        self.assertEqual(json.loads(out.getvalue()), {"ok": True})
        self.assertFalse(L.alert_path().exists())
        late = L.record_alert_result(
            {"token": token, "success": True, "exitCode": 0, "nowMs": NOW * 1000 + 5000}
        )
        self.assertFalse(late["applied"])
        self.assertEqual(late["reason"], "stale_token")
        self.assertFalse(L.alert_path().exists())

        # A corrupt file that is not replaced by a rejected claim is ignored.
        self.write_config()
        L.alert_path().write_text("not json", encoding="utf-8")
        self.assertEqual(L._read_alert_state(L.alert_path())["pending"], None)
        self.assertEqual(L._read_alert_state(L.alert_path())["lastAlertAt"], 0)

    def test_alert_commands_parse_one_line_json(self):
        self.write_config()
        claim_payload = self.payload()
        out = io.StringIO()
        with (
            mock.patch("sys.stdin", io.StringIO(json.dumps(claim_payload) + "\n")),
            redirect_stdout(out),
        ):
            self.assertEqual(L.main(["alert-claim"]), 0)
        claim = json.loads(out.getvalue())
        self.assertTrue(claim["claimed"])

        result_payload = {
            "token": claim["token"],
            "success": True,
            "exitCode": 0,
            "nowMs": NOW * 1000 + 1000,
        }
        out = io.StringIO()
        with (
            mock.patch("sys.stdin", io.StringIO(json.dumps(result_payload) + "\n")),
            redirect_stdout(out),
        ):
            self.assertEqual(L.main(["alert-result"]), 0)
        result = json.loads(out.getvalue())
        self.assertTrue(result["applied"])
        self.assertEqual(result["state"]["lastStatus"], "high")

    def test_legacy_cooldown_is_preserved_and_cancel_releases_claim(self):
        self.write_config()
        legacy = {
            "lastAlertAt": NOW * 1000 - 600_000,
            "lastAlertedReadingAt": NOW - 900,
            "lastStatus": "high",
            "lastPatientId": PATIENT,
        }
        delivery = {
            "status": "failed",
            "at": NOW * 1000 - 1000,
            "exitCode": 1,
            "sessionId": SESSION,
            "patientId": PATIENT,
            "readingTimestamp": NOW - 120,
            "alertStatus": "high",
        }
        L.state_dir().mkdir(parents=True, exist_ok=True)
        L.alert_path().write_text(
            json.dumps({**legacy, "pending": None, "delivery": delivery}),
            encoding="utf-8",
        )
        loaded = L._read_alert_state(L.alert_path())
        self.assertEqual(loaded["lastAlertAt"], legacy["lastAlertAt"])
        self.assertEqual(loaded["lastAlertedReadingAt"], legacy["lastAlertedReadingAt"])
        self.assertEqual(loaded["lastStatus"], "high")
        self.assertEqual(loaded["lastPatientId"], PATIENT)
        self.assertEqual(loaded["lastSessionId"], "")
        self.assertEqual(loaded["delivery"], delivery)

        expected = {**legacy, "lastSessionId": ""}
        claim = L.claim_alert(self.payload(expected=expected))
        self.assertTrue(claim["claimed"])
        token = claim["token"]

        wrong = L.record_alert_result(
            {"token": "0" * 32, "cancelled": True, "nowMs": NOW * 1000 + 10}
        )
        self.assertFalse(wrong["applied"])
        self.assertEqual(wrong["reason"], "stale_token")

        cancelled = L.record_alert_result(
            {"token": token, "cancelled": True, "nowMs": NOW * 1000 + 20}
        )
        self.assertTrue(cancelled["applied"])
        self.assertTrue(cancelled["cancelled"])
        state = cancelled["state"]
        self.assertIsNone(state["pending"])
        self.assertEqual(state["delivery"], delivery)
        for key, value in legacy.items():
            self.assertEqual(state[key], value)

        retry = L.claim_alert(self.payload(expected=expected, nowMs=NOW * 1000 + 30))
        self.assertTrue(retry["claimed"])

    def test_non_ascii_token_is_rejected(self):
        self.write_config()
        with self.assertRaises(L.ApiError) as ctx:
            L.record_alert_result(
                {
                    "token": "токен-не-является-hex",
                    "success": True,
                    "exitCode": 0,
                    "nowMs": NOW * 1000,
                }
            )
        self.assertEqual(ctx.exception.code, "invalid_input")
        out = io.StringIO()
        payload = json.dumps(
            {
                "token": "токен-не-является-hex",
                "success": True,
                "exitCode": 0,
                "nowMs": NOW * 1000,
            }
        )
        with (
            mock.patch("sys.stdin", io.StringIO(payload + "\n")),
            redirect_stdout(out),
        ):
            self.assertEqual(L.main(["alert-result"]), 0)
        self.assertEqual(
            json.loads(out.getvalue()), {"ok": False, "errorCode": "invalid_input"}
        )


if __name__ == "__main__":
    unittest.main()
