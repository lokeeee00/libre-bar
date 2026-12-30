import fcntl
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location(
    "librelink_up", ROOT / "bin" / "librelink_up.py"
)
L = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(L)

NOW = 1_800_000_000


def factory(ts):
    from datetime import datetime, timezone

    dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    return dt.strftime("%m/%d/%Y %I:%M:%S %p").replace(" 0", " ")


class FakeResponse:
    def __init__(self, payload):
        self.body = json.dumps(payload).encode("utf-8")
        self.headers = {}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, size=-1):
        return self.body if size < 0 else self.body[:size]


class FakeOpener:
    def __init__(self, handler):
        self.handler = handler

    def open(self, request, timeout=None):
        return self.handler(request)


def login_response():
    return {
        "status": 0,
        "data": {
            "user": {"id": "user-123"},
            "authTicket": {
                "token": "secret-token-value",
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


def connection(**extra):
    base = {
        "patientId": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        "firstName": "Anna",
        "lastName": "Test",
        "targetLow": 70,
        "targetHigh": 180,
        "uom": 1,
        "glucoseMeasurement": {
            "FactoryTimestamp": factory(NOW - 120),
            "ValueInMgPerDl": 112.4,
            "TrendArrow": 3,
            "isHigh": False,
            "isLow": False,
        },
    }
    base.update(extra)
    return base


class HelperTests(unittest.TestCase):
    def test_parse_factory_timestamp_is_utc(self):
        ts = L.parse_factory_timestamp("12/30/2022 4:47:40 PM")
        self.assertEqual(ts, 1672418860)
        self.assertIsNone(L.parse_factory_timestamp("2022-12-30T16:47:40Z"))
        self.assertIsNone(L.parse_factory_timestamp(""))
        self.assertIsNone(
            L.parse_factory_timestamp("12/30/2022 4:47:40 PM " + "x" * 80)
        )
        self.assertIsNone(L.parse_factory_timestamp(123))

    def test_resolve_host_allows_only_region_hosts(self):
        self.assertEqual(L.resolve_host("EU"), "api-eu.libreview.io")
        self.assertEqual(L.resolve_host("ru"), "api.libreview.ru")
        self.assertEqual(L.resolve_host("api-us.libreview.io"), "api-us.libreview.io")
        self.assertEqual(L.resolve_host("https://evil.example"), L.DEFAULT_HOST)
        self.assertEqual(L.resolve_host("evil.example"), L.DEFAULT_HOST)
        self.assertEqual(L.resolve_host(None), L.DEFAULT_HOST)

    def test_valid_number_rejects_non_numbers_and_huge_ints(self):
        self.assertFalse(L.valid_number(10**400, 10, 1000))
        self.assertFalse(L.valid_number(float("inf"), 10, 1000))
        self.assertFalse(L.valid_number(True, 0, 2))
        self.assertFalse(L.valid_number("100", 10, 1000))
        self.assertTrue(L.valid_number(100, 10, 1000))
        self.assertTrue(L.valid_number(100.5, 10, 1000))
        self.assertIsNone(
            L.parse_glucose_point(
                {
                    "FactoryTimestamp": factory(NOW - 60),
                    "ValueInMgPerDl": 10**400,
                },
                NOW,
            )
        )

    def test_parse_sensor_validates_activation_and_limits(self):
        now = NOW
        self.assertEqual(
            L.parse_sensor({"a": now - 3600, "w": 30, "pt": 4}, now),
            {"activatedAt": now - 3600, "warmupMinutes": 30, "productType": 4},
        )
        self.assertEqual(
            L.parse_sensor({"a": now - 60}, now),
            {"activatedAt": now - 60, "warmupMinutes": 0, "productType": 0},
        )
        invalid = [
            None,
            [],
            {},
            {"a": 1},
            {"a": now + 601},
            {"a": now - 60, "w": -1},
            {"a": now - 60, "w": 1441},
            {"a": now - 60, "pt": -1},
            {"a": now - 60, "pt": 101},
        ]
        for raw in invalid:
            self.assertIsNone(L.parse_sensor(raw, now), raw)

    def test_normalize_target_handles_mgdl_and_mmol(self):
        self.assertEqual(L.normalize_target(70, 70), 70)
        self.assertEqual(L.normalize_target(180, 180), 180)
        self.assertEqual(L.normalize_target(3.9, 70), 70)
        self.assertEqual(L.normalize_target(10.0, 180), 180)
        self.assertEqual(L.normalize_target(0, 70), 70)
        self.assertEqual(L.normalize_target("3.9", 70), 70)
        self.assertEqual(L.normalize_target(float("nan"), 70), 70)
        self.assertEqual(L.normalize_target(9999, 180), 180)

    def test_sanitize_name_strips_controls_and_bounds_length(self):
        self.assertEqual(L.sanitize_name("  Ann\n\tMarie  "), "Ann Marie")
        self.assertEqual(L.sanitize_name("x" * 200), "x" * 80)
        self.assertEqual(L.sanitize_name(None), "")
        self.assertEqual(L.sanitize_name("Ann\x00\x1b[31m"), "Ann [31m")

    def test_parse_glucose_point_validates_bounds_and_arrow(self):
        now = NOW
        good = L.parse_glucose_point(
            {
                "FactorTimestamp": "",
                "FactoryTimestamp": factory(now - 30),
                "ValueInMgPerDl": 100,
                "TrendArrow": 4,
            },
            now,
        )
        self.assertIsNotNone(good)
        self.assertEqual(good["trendArrow"], 4)
        self.assertEqual(good["mgdl"], 100.0)
        self.assertIsNone(
            L.parse_glucose_point(
                {"FactoryTimestamp": factory(now), "ValueInMgPerDl": 5}, now
            )
        )
        self.assertIsNone(
            L.parse_glucose_point(
                {"FactoryTimestamp": factory(now), "ValueInMgPerDl": 5000}, now
            )
        )
        self.assertIsNone(
            L.parse_glucose_point(
                {"FactoryTimestamp": factory(now + 3600), "ValueInMgPerDl": 100}, now
            )
        )
        self.assertIsNone(
            L.parse_glucose_point(
                {"FactoryTimestamp": "bad", "ValueInMgPerDl": 100}, now
            )
        )
        self.assertIsNone(
            L.parse_glucose_point(
                {"FactoryTimestamp": factory(now), "ValueInMgPerDl": True}, now
            )
        )
        unknown = L.parse_glucose_point(
            {"FactoryTimestamp": factory(now), "ValueInMgPerDl": 100, "TrendArrow": 9},
            now,
        )
        self.assertEqual(unknown["trendArrow"], 0)

    def test_pick_connection_honours_patient_id(self):
        a = {"patientId": "patient-a"}
        b = {"patientId": "patient-b"}
        self.assertEqual(L.pick_connection([a, b], ""), a)
        self.assertEqual(L.pick_connection([a, b], "patient-b"), b)
        with self.assertRaises(L.ApiError) as ctx:
            L.pick_connection([a], "missing")
        self.assertEqual(ctx.exception.code, "no_connection")
        with self.assertRaises(L.ApiError):
            L.pick_connection([], "")
        with self.assertRaises(L.ApiError):
            L.pick_connection([{"patientId": "../etc"}], "")
        self.assertEqual(L.pick_connection([{"patientId": "bad id"}, a], ""), a)

    def test_api_headers_hash_account_id(self):
        headers = L.api_headers("4.16.0", "tok", "user-1")
        import hashlib

        self.assertEqual(headers["account-id"], hashlib.sha256(b"user-1").hexdigest())
        self.assertEqual(headers["Authorization"], "Bearer tok")
        self.assertEqual(headers["product"], "llu.ios")
        self.assertEqual(headers["version"], "4.16.0")
        anon = L.api_headers("4.16.0")
        self.assertNotIn("Authorization", anon)
        self.assertNotIn("account-id", anon)


class LoginTests(unittest.TestCase):
    def setUp(self):
        self.cfg = {
            "email": "user@example.com",
            "password": "pw",
            "version": "4.16.0",
            "region": L.DEFAULT_HOST,
            "patientId": "",
        }

    def test_login_redirects_to_region_host(self):
        calls = []

        def fake_request(
            opener, host, method, path, headers, payload=None, deadline=None
        ):
            calls.append((host, method, path, headers, payload))
            if host == L.DEFAULT_HOST:
                return {"status": 0, "data": {"redirect": True, "region": "US"}}
            return login_response()

        with mock.patch.object(L, "request_json", side_effect=fake_request):
            auth = L.login(object(), self.cfg, L.DEFAULT_HOST)
        self.assertEqual(auth["host"], "api-us.libreview.io")
        self.assertEqual(auth["token"], "secret-token-value")
        self.assertEqual(auth["userId"], "user-123")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][4], {"email": "user@example.com", "password": "pw"})

    def test_login_redirect_loop_is_bounded(self):
        def fake_request(
            opener, host, method, path, headers, payload=None, deadline=None
        ):
            return {
                "status": 0,
                "data": {
                    "redirect": True,
                    "region": "US" if host == L.DEFAULT_HOST else "EU",
                },
            }

        with mock.patch.object(L, "request_json", side_effect=fake_request) as m:
            with self.assertRaises(L.ApiError) as ctx:
                L.login(object(), self.cfg, L.DEFAULT_HOST)
        self.assertEqual(ctx.exception.code, "invalid_response")
        self.assertEqual(m.call_count, 2)

    def test_login_error_mapping(self):
        cases = [
            ({"status": 2}, "bad_credentials"),
            ({"status": 429}, "rate_limited"),
            ({"status": 401}, "auth"),
            ({"status": 0, "data": {"user": {}}}, "invalid_response"),
            ({"status": 7}, "unexpected"),
            ([], "invalid_response"),
        ]
        for response, expected in cases:
            with mock.patch.object(L, "request_json", return_value=response):
                with self.assertRaises(L.ApiError) as ctx:
                    L.login(object(), self.cfg, L.DEFAULT_HOST)
            self.assertEqual(ctx.exception.code, expected, response)

    def test_login_http_401_maps_to_bad_credentials(self):
        import urllib.error

        def reject(request, timeout=None):
            raise urllib.error.HTTPError(
                request.full_url, 401, "Unauthorized", {}, io.BytesIO(b"")
            )

        opener = mock.Mock()
        opener.open.side_effect = reject
        with self.assertRaises(L.ApiError) as ctx:
            L.login(opener, self.cfg, L.DEFAULT_HOST)
        self.assertEqual(ctx.exception.code, "bad_credentials")

    def test_login_expires_falls_back_to_duration(self):
        response = login_response()
        response["data"]["authTicket"]["expires"] = None
        with mock.patch.object(L, "request_json", return_value=response):
            auth = L.login(object(), self.cfg, L.DEFAULT_HOST)
        self.assertGreater(auth["expires"], int(time.time()))


class HttpTests(unittest.TestCase):
    def test_request_json_blocks_redirect_outside_allowlist(self):
        import urllib.request

        handler = L.SafeRedirectHandler()
        request = urllib.request.Request("https://api-eu.libreview.io/llu/connections")
        self.assertIsNone(
            handler.redirect_request(
                request, None, 302, "Found", {}, "https://evil.example/x"
            )
        )
        self.assertIsNone(
            handler.redirect_request(
                request, None, 302, "Found", {}, "http://api-eu.libreview.io/x"
            )
        )
        self.assertIsNone(
            handler.redirect_request(
                request, None, 302, "Found", {}, "https://api-us.libreview.io/x"
            )
        )
        self.assertIsNone(
            handler.redirect_request(
                request, None, 302, "Found", {}, "https://api-eu.libreview.io:8443/x"
            )
        )
        self.assertIsNone(
            handler.redirect_request(
                request, None, 302, "Found", {}, "https://user@api-eu.libreview.io/x"
            )
        )
        self.assertIsNotNone(
            handler.redirect_request(
                request, None, 302, "Found", {}, "https://api-eu.libreview.io:443/x"
            )
        )
        self.assertIsNotNone(
            handler.redirect_request(
                request, None, 302, "Found", {}, "/llu/connections/next"
            )
        )

    def test_request_json_never_uses_non_allowlisted_host(self):
        with self.assertRaises(L.ApiError) as ctx:
            L.request_json(object(), "evil.example", "GET", "/llu/connections", {})
        self.assertEqual(ctx.exception.code, "unexpected")

    def test_request_json_maps_http_errors(self):
        import urllib.error

        for status, expected in [
            (429, "rate_limited"),
            (401, "auth"),
            (403, "auth"),
            (404, "no_connection"),
            (500, "unexpected"),
        ]:
            opener = mock.Mock()
            opener.open.side_effect = urllib.error.HTTPError(
                "https://api-eu.libreview.io", status, "err", {}, io.BytesIO(b"")
            )
            with self.assertRaises(L.ApiError) as ctx:
                L.request_json(
                    opener, "api-eu.libreview.io", "GET", "/llu/connections", {}
                )
            self.assertEqual(ctx.exception.code, expected)

    def test_request_json_limits_oversized_body(self):
        class Response:
            headers = {}

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, n):
                return b"x" * n

        opener = mock.Mock()
        opener.open.return_value = Response()
        with self.assertRaises(L.ApiError) as ctx:
            L.request_json(opener, "api-eu.libreview.io", "GET", "/llu/connections", {})
        self.assertEqual(ctx.exception.code, "invalid_response")

    def test_save_cookies_is_private_and_atomic(self):
        import http.cookiejar

        jar = http.cookiejar.MozillaCookieJar()
        jar.set_cookie(
            http.cookiejar.Cookie(
                version=0,
                name="session",
                value="value",
                port=None,
                port_specified=False,
                domain="api-eu.libreview.io",
                domain_specified=True,
                domain_initial_dot=False,
                path="/",
                path_specified=True,
                secure=True,
                expires=None,
                discard=False,
                comment=None,
                comment_url=None,
                rest={},
                rfc2109=False,
            )
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state" / "cookies.txt"
            L.save_cookies(jar, path)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertIn("api-eu.libreview.io", path.read_text(encoding="utf-8"))
            self.assertEqual(
                sorted(p.name for p in path.parent.iterdir()), ["cookies.txt"]
            )

    def test_request_json_rejects_garbage(self):
        class Response:
            headers = {}

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, n):
                return b"<html>not json</html>"

        opener = mock.Mock()
        opener.open.return_value = Response()
        with self.assertRaises(L.ApiError) as ctx:
            L.request_json(opener, "api-eu.libreview.io", "GET", "/llu/connections", {})
        self.assertEqual(ctx.exception.code, "invalid_response")


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.state = base / "state"
        self.creds = base / "config" / "librelink-up.json"
        self.creds.parent.mkdir(parents=True)
        self.creds.write_text(
            json.dumps({"email": "user@example.com", "password": "pw", "region": "EU"}),
            encoding="utf-8",
        )
        os.chmod(self.creds, 0o600)
        self.env = mock.patch.dict(
            os.environ,
            {
                "LIBRELINK_UP_CONFIG": str(self.creds),
                "LIBRELINK_UP_STATE_DIR": str(self.state),
            },
        )
        self.env.start()
        self.now = NOW
        self.time_patch = mock.patch.object(L.time, "time", return_value=float(NOW))
        self.time_patch.start()
        self.fake_jar = mock.Mock()
        self.opener = object()

    def tearDown(self):
        self.time_patch.stop()
        self.env.stop()
        self.tmp.cleanup()

    def graph_point(self, ts, mgdl, arrow=3):
        return {
            "FactoryTimestamp": factory(ts),
            "ValueInMgPerDl": mgdl,
            "TrendArrow": arrow,
        }

    def fake_api(self, connections, graph, counter=None):
        def fake_request(
            opener, host, method, path, headers, payload=None, deadline=None
        ):
            if counter is not None:
                counter.append((method, path, host))
            if path == "/llu/auth/login":
                data = login_response()
                data["data"]["authTicket"]["expires"] = self.now + 7200
                return data
            if path == "/llu/connections":
                return {"status": 0, "data": connections}
            if path.endswith("/graph"):
                return {"status": 0, "data": graph}
            raise AssertionError(path)

        return fake_request

    def test_snapshot_filters_bounds_and_writes_private_cache(self):
        old = self.graph_point(self.now - 30 * 3600, 90)
        recent = [
            self.graph_point(self.now - 15 * 60 * (i + 1), 100 + i) for i in range(12)
        ]
        recent.reverse()
        graph = {
            "connection": connection(),
            "graphData": [old] + recent + [{"bad": True}],
        }
        counter = []
        with (
            mock.patch.object(L, "build_opener", return_value=self.opener),
            mock.patch.object(L, "load_cookies", return_value=self.fake_jar),
            mock.patch.object(L, "save_cookies"),
            mock.patch.object(
                L,
                "request_json",
                side_effect=self.fake_api([connection()], graph, counter),
            ),
        ):
            snap = L.build_snapshot()

        self.assertTrue(snap["ok"])
        self.assertEqual(
            snap["patient"],
            {"name": "Anna Test", "patientId": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"},
        )
        self.assertEqual(snap["current"]["mgdl"], 112.4)
        self.assertEqual(snap["targetLowMgdl"], 70)
        self.assertEqual(snap["targetHighMgdl"], 180)
        self.assertEqual(len(snap["graph"]), 13)
        self.assertTrue(
            all(
                p["t"] >= snap["fetchedAt"] - L.GRAPH_WINDOW_SECONDS - 60
                for p in snap["graph"]
            )
        )
        self.assertEqual(snap["graph"], sorted(snap["graph"], key=lambda p: p["t"]))

        cache = L.cache_path()
        self.assertEqual(stat.S_IMODE(cache.stat().st_mode), 0o600)
        cache_text = cache.read_text(encoding="utf-8")
        self.assertNotIn("secret-token-value", cache_text)
        self.assertNotIn("user@example.com", cache_text)
        self.assertNotIn('"pw"', cache_text)
        self.assertEqual(json.loads(cache_text), snap)
        auth = json.loads(L.auth_path().read_text(encoding="utf-8"))
        self.assertEqual(auth["token"], "secret-token-value")
        self.assertEqual(auth["host"], "api-eu.libreview.io")
        self.assertEqual(stat.S_IMODE(L.auth_path().stat().st_mode), 0o600)
        self.assertEqual(sum(1 for m, p, h in counter if p == "/llu/auth/login"), 1)

    def test_snapshot_reuses_valid_token_and_reauths_once_on_401(self):
        # First call logs in and stores the auth cache.
        counter = []
        with (
            mock.patch.object(L, "build_opener", return_value=self.opener),
            mock.patch.object(L, "load_cookies", return_value=self.fake_jar),
            mock.patch.object(L, "save_cookies"),
            mock.patch.object(
                L,
                "request_json",
                side_effect=self.fake_api(
                    [connection()],
                    {"connection": connection(), "graphData": []},
                    counter,
                ),
            ),
        ):
            L.build_snapshot()
        self.assertEqual(sum(1 for m, p, h in counter if p == "/llu/auth/login"), 1)

        # Second call reuses the token.
        counter2 = []
        with (
            mock.patch.object(L, "build_opener", return_value=self.opener),
            mock.patch.object(L, "load_cookies", return_value=self.fake_jar),
            mock.patch.object(L, "save_cookies"),
            mock.patch.object(
                L,
                "request_json",
                side_effect=self.fake_api(
                    [connection()],
                    {"connection": connection(), "graphData": []},
                    counter2,
                ),
            ),
        ):
            L.build_snapshot()
        self.assertEqual(sum(1 for m, p, h in counter2 if p == "/llu/auth/login"), 0)

        # Third call: first connections request returns 401, helper logs in again and retries once.
        state = {"connections_calls": 0}

        def fake_request(
            opener, host, method, path, headers, payload=None, deadline=None
        ):
            if path == "/llu/auth/login":
                counter2.append((method, path, host))
                data = login_response()
                data["data"]["authTicket"]["expires"] = self.now + 7200
                return data
            if path == "/llu/connections":
                state["connections_calls"] += 1
                if state["connections_calls"] == 1:
                    return {"status": 401}
                return {"status": 0, "data": [connection()]}
            return {"status": 0, "data": {"connection": connection(), "graphData": []}}

        with (
            mock.patch.object(L, "build_opener", return_value=self.opener),
            mock.patch.object(L, "load_cookies", return_value=self.fake_jar),
            mock.patch.object(L, "save_cookies"),
            mock.patch.object(L, "request_json", side_effect=fake_request),
        ):
            snap = L.build_snapshot()
        self.assertTrue(snap["ok"])
        self.assertEqual(state["connections_calls"], 2)
        self.assertEqual(sum(1 for m, p, h in counter2 if p == "/llu/auth/login"), 1)

    def test_snapshot_http_401_triggers_reauth_once(self):
        import urllib.error

        L.state_dir().mkdir(parents=True, exist_ok=True)
        L.write_auth(
            L.auth_path(),
            {
                "token": "stale-token",
                "userId": "user-123",
                "expires": self.now + 7200,
                "host": L.DEFAULT_HOST,
            },
            L.email_hash("user@example.com"),
        )
        state = {"connections": 0, "login": 0}

        def handle(request):
            path = urllib.parse.urlsplit(request.full_url).path
            if path == "/llu/auth/login":
                state["login"] += 1
                data = login_response()
                data["data"]["authTicket"]["token"] = "fresh-token"
                data["data"]["authTicket"]["expires"] = self.now + 7200
                return FakeResponse(data)
            if path == "/llu/connections":
                state["connections"] += 1
                if state["connections"] == 1:
                    raise urllib.error.HTTPError(
                        request.full_url, 401, "Unauthorized", {}, io.BytesIO(b"")
                    )
                return FakeResponse({"status": 0, "data": [connection()]})
            return FakeResponse(
                {"status": 0, "data": {"connection": connection(), "graphData": []}}
            )

        with (
            mock.patch.object(L, "build_opener", return_value=FakeOpener(handle)),
            mock.patch.object(L, "load_cookies", return_value=self.fake_jar),
            mock.patch.object(L, "save_cookies"),
        ):
            snap = L.build_snapshot()
        self.assertTrue(snap["ok"])
        self.assertEqual(state["connections"], 2)
        self.assertEqual(state["login"], 1)
        auth = json.loads(L.auth_path().read_text(encoding="utf-8"))
        self.assertEqual(auth["token"], "fresh-token")

    def test_snapshot_http_401_twice_removes_auth_and_raises_auth(self):
        import urllib.error

        L.state_dir().mkdir(parents=True, exist_ok=True)
        L.write_auth(
            L.auth_path(),
            {
                "token": "stale-token",
                "userId": "user-123",
                "expires": self.now + 7200,
                "host": L.DEFAULT_HOST,
            },
            L.email_hash("user@example.com"),
        )
        state = {"connections": 0, "login": 0}

        def handle(request):
            path = urllib.parse.urlsplit(request.full_url).path
            if path == "/llu/auth/login":
                state["login"] += 1
                data = login_response()
                data["data"]["authTicket"]["expires"] = self.now + 7200
                return FakeResponse(data)
            state["connections"] += 1
            raise urllib.error.HTTPError(
                request.full_url, 401, "Unauthorized", {}, io.BytesIO(b"")
            )

        with (
            mock.patch.object(L, "build_opener", return_value=FakeOpener(handle)),
            mock.patch.object(L, "load_cookies", return_value=self.fake_jar),
            mock.patch.object(L, "save_cookies"),
        ):
            with self.assertRaises(L.ApiError) as ctx:
                L.build_snapshot()
        self.assertEqual(ctx.exception.code, "auth")
        self.assertEqual(state["connections"], 2)
        self.assertEqual(state["login"], 1)
        self.assertFalse(L.auth_path().exists())

    def test_snapshot_honours_patient_id_and_builds_from_graph_when_measurement_missing(
        self,
    ):
        self.creds.write_text(
            json.dumps(
                {
                    "email": "user@example.com",
                    "password": "pw",
                    "region": "EU",
                    "patientId": "patient-b",
                }
            ),
            encoding="utf-8",
        )
        conn_a = connection(patientId="patient-a", firstName="Wrong")
        conn_b = connection(
            patientId="patient-b",
            firstName="Right",
            glucoseMeasurement=None,
            targetLow=3.9,
            targetHigh=10.0,
        )
        points = [
            self.graph_point(self.now - 600, 95, 4),
            self.graph_point(self.now - 1200, 90, 3),
        ]
        graph = {"connection": conn_b, "graphData": points}
        with (
            mock.patch.object(L, "build_opener", return_value=self.opener),
            mock.patch.object(L, "load_cookies", return_value=self.fake_jar),
            mock.patch.object(L, "save_cookies"),
            mock.patch.object(
                L, "request_json", side_effect=self.fake_api([conn_a, conn_b], graph)
            ),
        ):
            snap = L.build_snapshot()
        self.assertEqual(snap["patient"]["name"], "Right Test")
        self.assertEqual(snap["patient"]["patientId"], "patient-b")
        self.assertEqual(snap["current"]["mgdl"], 95)
        self.assertEqual(snap["current"]["trendArrow"], 4)
        self.assertEqual(snap["current"]["timestamp"], self.now - 600)
        self.assertEqual((snap["targetLowMgdl"], snap["targetHighMgdl"]), (70, 180))
        self.assertEqual(
            [p["t"] for p in snap["graph"]], [self.now - 1200, self.now - 600]
        )

    def test_snapshot_rejects_graph_connection_for_another_patient(self):
        wrong = connection(patientId="patient-b", firstName="Wrong")
        graph = {
            "connection": wrong,
            "graphData": [self.graph_point(self.now - 60, 150, 2)],
        }
        with (
            mock.patch.object(L, "build_opener", return_value=self.opener),
            mock.patch.object(L, "load_cookies", return_value=self.fake_jar),
            mock.patch.object(L, "save_cookies"),
            mock.patch.object(
                L, "request_json", side_effect=self.fake_api([connection()], graph)
            ),
        ):
            with self.assertRaises(L.ApiError) as ctx:
                L.build_snapshot()
        self.assertEqual(ctx.exception.code, "invalid_response")
        self.assertFalse(L.cache_path().exists())

    def test_snapshot_picks_newest_valid_measurement_across_sources(self):
        stale_connection = connection()
        stale_connection["glucoseMeasurement"] = self.graph_point(
            self.now - 3600, 88, 1
        )
        newest_readings = [
            self.graph_point(self.now - 300, 99, 2),
            self.graph_point(self.now - 60, 145, 5),
        ]
        graph = {
            "connection": stale_connection,
            "graphData": list(reversed(newest_readings)),
        }
        with (
            mock.patch.object(L, "build_opener", return_value=self.opener),
            mock.patch.object(L, "load_cookies", return_value=self.fake_jar),
            mock.patch.object(L, "save_cookies"),
            mock.patch.object(
                L,
                "request_json",
                side_effect=self.fake_api([stale_connection], graph),
            ),
        ):
            snap = L.build_snapshot()
        self.assertEqual(snap["current"]["timestamp"], self.now - 60)
        self.assertEqual(snap["current"]["mgdl"], 145)
        self.assertEqual(snap["current"]["trendArrow"], 5)

    def test_snapshot_uses_valid_connection_measurement_when_graph_one_is_corrupt(self):
        graph_connection = connection()
        graph_connection["glucoseMeasurement"] = {
            "FactoryTimestamp": "bad",
            "ValueInMgPerDl": 999,
        }
        valid_connection = connection()
        valid_connection["glucoseMeasurement"] = self.graph_point(
            self.now - 120, 123, 4
        )
        graph = {
            "connection": graph_connection,
            "graphData": [self.graph_point(self.now - 600, 95, 1)],
        }
        with (
            mock.patch.object(L, "build_opener", return_value=self.opener),
            mock.patch.object(L, "load_cookies", return_value=self.fake_jar),
            mock.patch.object(L, "save_cookies"),
            mock.patch.object(
                L,
                "request_json",
                side_effect=self.fake_api([valid_connection], graph),
            ),
        ):
            snap = L.build_snapshot()
        self.assertEqual(snap["current"]["timestamp"], self.now - 120)
        self.assertEqual(snap["current"]["mgdl"], 123)
        self.assertEqual(snap["current"]["trendArrow"], 4)

    def test_read_auth_ignores_malformed_field_types(self):
        digest = L.email_hash("user@example.com")
        base = {
            "token": "token",
            "userId": "user-123",
            "expires": self.now + 7200,
            "host": L.DEFAULT_HOST,
            "emailHash": digest,
            "sessionId": "a" * 32,
            "obtainedAt": 1,
        }
        corrupt_values = {
            "host": [],
            "token": {"value": "x"},
            "userId": 123,
            "expires": [],
            "emailHash": [],
            "sessionId": [],
            "obtainedAt": "bad",
        }
        path = self.state / "auth.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        for key, bad in corrupt_values.items():
            with self.subTest(key=key):
                data = dict(base)
                data[key] = bad
                path.write_text(json.dumps(data), encoding="utf-8")
                self.assertIsNone(L.read_auth(path, digest, "a" * 32))

    def test_snapshot_graph_is_capped(self):
        points = [self.graph_point(self.now - 10 * (i + 1), 100, 3) for i in range(600)]
        graph = {"connection": connection(), "graphData": points}
        with (
            mock.patch.object(L, "build_opener", return_value=self.opener),
            mock.patch.object(L, "load_cookies", return_value=self.fake_jar),
            mock.patch.object(L, "save_cookies"),
            mock.patch.object(
                L, "request_json", side_effect=self.fake_api([connection()], graph)
            ),
        ):
            snap = L.build_snapshot()
        self.assertEqual(len(snap["graph"]), L.MAX_GRAPH_POINTS)
        self.assertLessEqual(snap["graph"][-1]["t"], snap["fetchedAt"])

    def test_snapshot_errors_do_not_overwrite_last_good_cache(self):
        good_cache = '{"ok":true,"keep":1}'
        L.state_dir().mkdir(parents=True, exist_ok=True)
        L.cache_path().write_text(good_cache, encoding="utf-8")

        # Missing credentials.
        self.creds.unlink()
        with self.assertRaises(L.ApiError) as ctx:
            L.build_snapshot()
        self.assertEqual(ctx.exception.code, "missing_credentials")

        # Rate limited after login.
        self.creds.write_text(
            json.dumps({"email": "user@example.com", "password": "pw", "region": "EU"}),
            encoding="utf-8",
        )
        with (
            mock.patch.object(L, "build_opener", return_value=self.opener),
            mock.patch.object(L, "load_cookies", return_value=self.fake_jar),
            mock.patch.object(L, "save_cookies"),
            mock.patch.object(
                L, "request_json", side_effect=L.ApiError("rate_limited")
            ),
        ):
            with self.assertRaises(L.ApiError) as ctx:
                L.build_snapshot()
        self.assertEqual(ctx.exception.code, "rate_limited")
        self.assertEqual(L.cache_path().read_text(encoding="utf-8"), good_cache)

    def test_cli_emits_only_bounded_error_json(self):
        with mock.patch.object(
            L, "build_snapshot", side_effect=L.ApiError("bad_credentials")
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = L.cmd_fetch()
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue(), '{"ok":false,"errorCode":"bad_credentials"}\n')

        with mock.patch.object(
            L, "build_snapshot", side_effect=RuntimeError("secret-token-value")
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = L.cmd_fetch()
        self.assertEqual(rc, 0)
        self.assertEqual(
            json.loads(buf.getvalue()), {"ok": False, "errorCode": "unexpected"}
        )

    def test_cli_publishes_error_only_without_good_cache(self):
        self.assertFalse(L.cache_path().exists())
        with mock.patch.object(
            L, "build_snapshot", side_effect=L.ApiError("bad_credentials")
        ):
            with redirect_stdout(io.StringIO()):
                L.cmd_fetch()
        cache = L.cache_path()
        self.assertEqual(
            json.loads(cache.read_text(encoding="utf-8")),
            {"ok": False, "errorCode": "bad_credentials"},
        )
        self.assertEqual(stat.S_IMODE(cache.stat().st_mode), 0o600)

        # A published error may be replaced by a newer error.
        with mock.patch.object(L, "build_snapshot", side_effect=L.ApiError("network")):
            with redirect_stdout(io.StringIO()):
                L.cmd_fetch()
        self.assertEqual(
            json.loads(cache.read_text(encoding="utf-8")),
            {"ok": False, "errorCode": "network"},
        )

        # Once real readings exist, errors must not replace them; instead they
        # are published to the separate refresh-error state file.
        good_cache = '{"ok":true,"keep":1}'
        cache.write_text(good_cache, encoding="utf-8")

        def fail_after_attempt(*args, **kwargs):
            kwargs["attempt"].update({"fetchSeq": 5, "sessionId": "d" * 32})
            raise L.ApiError("rate_limited")

        with mock.patch.object(L, "build_snapshot", side_effect=fail_after_attempt):
            with redirect_stdout(io.StringIO()):
                L.cmd_fetch()
        self.assertEqual(cache.read_text(encoding="utf-8"), good_cache)
        self.assertEqual(
            json.loads(L.error_state_path().read_text(encoding="utf-8")),
            {
                "ok": False,
                "errorCode": "rate_limited",
                "attemptedAt": NOW,
                "attemptSeq": 5,
                "sessionId": "d" * 32,
            },
        )

    def test_configure_writes_private_file_and_clears_auth(self):
        L.state_dir().mkdir(parents=True, exist_ok=True)
        L.auth_path().write_text("{}", encoding="utf-8")
        L.cookie_path().write_text("", encoding="utf-8")
        L.cache_path().write_text('{"ok":true,"old":1}', encoding="utf-8")
        args = mock.Mock(email="new@example.com", region="RU", patient_id="patient-x")
        with (
            mock.patch.object(L, "login", return_value=verified_auth()),
            mock.patch("builtins.input", return_value=""),
            mock.patch("getpass.getpass", return_value="new-password"),
        ):
            rc = L.cmd_configure(args)
        self.assertEqual(rc, 0)
        saved = json.loads(self.creds.read_text(encoding="utf-8"))
        self.assertEqual(saved["email"], "new@example.com")
        self.assertEqual(saved["password"], "new-password")
        self.assertEqual(saved["region"], "RU")
        self.assertEqual(saved["patientId"], "patient-x")
        self.assertEqual(stat.S_IMODE(self.creds.stat().st_mode), 0o600)
        auth = json.loads(L.auth_path().read_text(encoding="utf-8"))
        self.assertEqual(auth["token"], "verified-token")
        self.assertEqual(auth["sessionId"], saved["sessionId"])
        self.assertTrue(L.cookie_path().exists())
        self.assertFalse(L.cache_path().exists())

    def test_configure_patient_id_clearing_and_email_change(self):
        L.state_dir().mkdir(parents=True, exist_ok=True)
        base = {
            "email": "old@example.com",
            "password": "old-pw",
            "region": "EU",
            "patientId": "old-id",
        }
        L.atomic_write(self.creds, json.dumps(base))

        # Explicit --patient-id "" clears the stored patient.
        args = mock.Mock(email="old@example.com", region="EU", patient_id="")
        with (
            mock.patch.object(L, "login", return_value=verified_auth()),
            mock.patch("getpass.getpass", return_value="old-pw"),
        ):
            rc = L.cmd_configure(args)
        self.assertEqual(rc, 0)
        saved = json.loads(self.creds.read_text(encoding="utf-8"))
        self.assertNotIn("patientId", saved)

        # Interactive "-" clears the stored patient.
        L.atomic_write(self.creds, json.dumps(base))
        args = mock.Mock(email=None, region=None, patient_id=None)
        with (
            mock.patch.object(L, "login", return_value=verified_auth()),
            mock.patch("builtins.input", side_effect=["", "", "-"]),
            mock.patch("getpass.getpass", return_value=""),
        ):
            rc = L.cmd_configure(args)
        self.assertEqual(rc, 0)
        saved = json.loads(self.creds.read_text(encoding="utf-8"))
        self.assertNotIn("patientId", saved)
        self.assertEqual(saved["email"], "old@example.com")

        # Changing the account drops the old patient ID even with empty input.
        L.atomic_write(self.creds, json.dumps(base))
        args = mock.Mock(email=None, region=None, patient_id=None)
        with (
            mock.patch.object(L, "login", return_value=verified_auth()),
            mock.patch("builtins.input", side_effect=["new@example.com", "", ""]),
            mock.patch("getpass.getpass", return_value="new-pw"),
        ):
            rc = L.cmd_configure(args)
        self.assertEqual(rc, 0)
        saved = json.loads(self.creds.read_text(encoding="utf-8"))
        self.assertNotIn("patientId", saved)
        self.assertEqual(saved["email"], "new@example.com")

    def test_configure_failed_login_preserves_existing_account_state(self):
        L.state_dir().mkdir(parents=True, exist_ok=True)
        old_config = json.dumps(
            {"email": "old@example.com", "password": "old-pw", "region": "EU"}
        )
        self.creds.write_text(old_config, encoding="utf-8")
        files = {
            L.auth_path(): '{"token":"old"}',
            L.cookie_path(): "old-cookies",
            L.cache_path(): '{"ok":true,"old":1}',
            L.alert_path(): '{"lastAlertAt":123}',
            L.error_state_path(): '{"ok":false,"errorCode":"network"}',
            L.meta_path(): '{"sessionId":"old","nextFetchSeq":2}',
        }
        for path, text in files.items():
            L.atomic_write(path, text)
        args = mock.Mock(email="new@example.com", region="RU", patient_id="patient-new")
        err = io.StringIO()
        with (
            mock.patch.object(
                L, "login", side_effect=L.ApiError("bad_credentials")
            ) as login,
            mock.patch("getpass.getpass", return_value="new-password"),
            redirect_stderr(err),
        ):
            rc = L.cmd_configure(args)
        self.assertEqual(rc, 1)
        self.assertIn("rejected", err.getvalue())
        login.assert_called_once()
        self.assertEqual(self.creds.read_text(encoding="utf-8"), old_config)
        for path, text in files.items():
            self.assertEqual(path.read_text(encoding="utf-8"), text, path)

    def test_configure_conflicts_if_account_changes_during_login(self):
        old_config = json.dumps(
            {"email": "old@example.com", "password": "old-pw", "region": "EU"}
        )
        L.state_dir().mkdir(parents=True, exist_ok=True)
        self.creds.write_text(old_config, encoding="utf-8")

        def login_then_logout(*args, **kwargs):
            self.creds.unlink()
            return verified_auth()

        args = mock.Mock(email="new@example.com", region="RU", patient_id="patient-new")
        err = io.StringIO()
        with (
            mock.patch.object(L, "login", side_effect=login_then_logout) as login,
            mock.patch("getpass.getpass", return_value="new-password"),
            redirect_stderr(err),
        ):
            rc = L.cmd_configure(args)
        self.assertEqual(rc, 1)
        self.assertIn("Account changed", err.getvalue())
        login.assert_called_once()
        self.assertFalse(self.creds.exists())
        for path in (L.auth_path(), L.cookie_path(), L.cache_path(), L.alert_path()):
            self.assertFalse(path.exists(), path)


class SaveCredentialsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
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

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def run_cli(self, raw):
        out = io.StringIO()
        with (
            mock.patch.object(L, "login", return_value=verified_auth()),
            mock.patch("sys.stdin", io.StringIO(raw)),
            redirect_stdout(out),
        ):
            rc = L.cmd_save_credentials()
        self.assertEqual(rc, 0)
        lines = [line for line in out.getvalue().splitlines() if line]
        self.assertEqual(len(lines), 1)
        return json.loads(lines[0])

    def test_saves_private_config_and_clears_sessions(self):
        L.state_dir().mkdir(parents=True, exist_ok=True)
        for path in (L.auth_path(), L.cookie_path(), L.cache_path(), L.alert_path()):
            path.write_text("old", encoding="utf-8")
        payload = {
            "email": "  user@example.com ",
            "password": "secret-password",
            "region": "ru",
            "patientId": "patient-x",
        }
        raw = json.dumps(payload)
        result = self.run_cli(raw)
        self.assertEqual(result, {"ok": True})
        saved = json.loads(self.creds.read_text(encoding="utf-8"))
        self.assertEqual(saved["email"], "user@example.com")
        self.assertEqual(saved["password"], "secret-password")
        self.assertEqual(saved["region"], "RU")
        self.assertEqual(saved["patientId"], "patient-x")
        self.assertEqual(stat.S_IMODE(self.creds.stat().st_mode), 0o600)
        auth = json.loads(L.auth_path().read_text(encoding="utf-8"))
        self.assertEqual(auth["token"], "verified-token")
        self.assertEqual(auth["sessionId"], saved["sessionId"])
        self.assertTrue(L.cookie_path().exists())
        for path in (L.cache_path(), L.alert_path(), L.error_state_path()):
            self.assertFalse(path.exists(), path)

    def test_reads_one_line_while_stdin_stays_open(self):
        # The panel's Process keeps stdin open after writing the payload, so
        # save-credentials must finish on the trailing newline, not on EOF.
        class OneLineStdin:
            def __init__(self, line):
                self.line = line
                self.calls = 0

            def readline(self, limit=-1):
                self.calls += 1
                if self.calls > 1:
                    raise AssertionError("waiting for EOF instead of one line")
                return self.line

            def read(self, *args):
                raise AssertionError("must not read stdin until EOF")

        payload = (
            json.dumps(
                {
                    "email": "user@example.com",
                    "password": "secret-password",
                    "region": "EU",
                    "patientId": "",
                }
            )
            + "\n"
        )
        stdin = OneLineStdin(payload)
        out = io.StringIO()
        with (
            mock.patch.object(L, "login", return_value=verified_auth()),
            mock.patch("sys.stdin", stdin),
            redirect_stdout(out),
        ):
            self.assertEqual(L.cmd_save_credentials(), 0)
        self.assertEqual(stdin.calls, 1)
        self.assertEqual(json.loads(out.getvalue()), {"ok": True})
        saved = json.loads(self.creds.read_text(encoding="utf-8"))
        self.assertEqual(saved["email"], "user@example.com")
        self.assertNotIn("patientId", saved)

    def test_failed_commit_does_not_resurrect_logged_out_account(self):
        payload = json.dumps(
            {
                "email": "old@example.com",
                "password": "secret-password",
                "region": "EU",
                "patientId": "",
            }
        )
        self.assertEqual(self.run_cli(payload), {"ok": True})
        L.state_dir().mkdir(parents=True, exist_ok=True)
        L.atomic_write(L.cache_path(), '{"ok":true,"old":1}')

        def login_then_logout(*args, **kwargs):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(L.cmd_logout(), 0)
            return verified_auth("raced-token")

        out = io.StringIO()
        new_payload = json.dumps(
            {
                "email": "new@example.com",
                "password": "new-password",
                "region": "RU",
                "patientId": "patient-new",
            }
        )
        with (
            mock.patch.object(L, "login", side_effect=login_then_logout),
            mock.patch("sys.stdin", io.StringIO(new_payload)),
            redirect_stdout(out),
        ):
            self.assertEqual(L.cmd_save_credentials(), 0)
        self.assertEqual(
            json.loads(out.getvalue()), {"ok": False, "errorCode": "conflict"}
        )
        for path in (
            self.creds,
            L.auth_path(),
            L.cookie_path(),
            L.cache_path(),
            L.alert_path(),
            L.error_state_path(),
            L.meta_path(),
        ):
            self.assertFalse(path.exists(), path)

    def test_account_info_prefills_form_without_exposing_password(self):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = L.cmd_account_info()
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out.getvalue()), {"ok": False})

        self.run_cli(
            json.dumps(
                {
                    "email": "user@example.com",
                    "password": "secret-password",
                    "region": "RU",
                    "patientId": "patient-x",
                }
            )
        )
        out = io.StringIO()
        with redirect_stdout(out):
            rc = L.cmd_account_info()
        self.assertEqual(rc, 0)
        raw = out.getvalue()
        self.assertNotIn("secret-password", raw)
        self.assertNotIn("password", raw)
        self.assertEqual(
            json.loads(raw),
            {
                "ok": True,
                "email": "user@example.com",
                "region": "RU",
                "patientId": "patient-x",
            },
        )

    def test_saves_client_version_from_payload(self):
        raw = json.dumps(
            {
                "email": "user@example.com",
                "password": "secret",
                "region": "EU",
                "patientId": "",
                "version": "4.21.0",
            }
        )
        self.assertEqual(self.run_cli(raw), {"ok": True})
        saved = json.loads(self.creds.read_text(encoding="utf-8"))
        self.assertEqual(saved["version"], "4.21.0")
        raw2 = json.dumps(
            {
                "email": "user@example.com",
                "password": "secret",
                "region": "EU",
                "patientId": "",
                "version": "bad",
            }
        )
        self.assertEqual(self.run_cli(raw2), {"ok": True})
        saved2 = json.loads(self.creds.read_text(encoding="utf-8"))
        self.assertEqual(saved2["version"], "4.21.0")

    def test_rejects_invalid_payloads_without_touching_existing_config(self):
        self.creds.write_text(
            '{"email":"old@example.com","password":"pw"}', encoding="utf-8"
        )
        before = self.creds.read_text(encoding="utf-8")
        cases = [
            ("not json", "invalid_input"),
            ("[]", "invalid_input"),
            (json.dumps({"email": "bad", "password": "pw"}), "invalid_email"),
            (
                json.dumps({"email": "a b@example.com", "password": "pw"}),
                "invalid_email",
            ),
            (
                json.dumps({"email": "a@example.com", "password": ""}),
                "invalid_password",
            ),
            (
                json.dumps({"email": "a@example.com", "password": "x" * 513}),
                "invalid_password",
            ),
            (
                json.dumps(
                    {"email": "a@example.com", "password": "pw", "region": "XX"}
                ),
                "invalid_region",
            ),
            (
                json.dumps(
                    {"email": "a@example.com", "password": "pw", "patientId": "../bad"}
                ),
                "invalid_patient_id",
            ),
            ("x" * 9000, "invalid_input"),
        ]
        for raw, code in cases:
            with self.subTest(code=code, raw=raw[:40]):
                result = self.run_cli(raw)
                self.assertEqual(result, {"ok": False, "errorCode": code})
                self.assertEqual(self.creds.read_text(encoding="utf-8"), before)

    def test_failed_login_preserves_existing_account_state(self):
        payload = {
            "email": "new@example.com",
            "password": "new-password",
            "region": "RU",
            "patientId": "patient-new",
        }
        old_files = {
            self.creds: json.dumps(
                {"email": "old@example.com", "password": "old-pw", "region": "EU"}
            ),
            L.auth_path(): '{"token":"old-token"}',
            L.cookie_path(): "old-cookies",
            L.cache_path(): '{"ok":true,"old":1}',
            L.alert_path(): '{"lastAlertAt":123}',
            L.error_state_path(): '{"ok":false,"errorCode":"network"}',
            L.meta_path(): '{"sessionId":"old","nextFetchSeq":2}',
        }
        for code in ("bad_credentials", "rate_limited", "network", "auth"):
            with self.subTest(code=code):
                for path, text in old_files.items():
                    L.atomic_write(path, text)
                out = io.StringIO()
                with (
                    mock.patch.object(
                        L, "login", side_effect=L.ApiError(code)
                    ) as login,
                    mock.patch("sys.stdin", io.StringIO(json.dumps(payload) + "\n")),
                    redirect_stdout(out),
                ):
                    self.assertEqual(L.cmd_save_credentials(), 0)
                self.assertEqual(
                    json.loads(out.getvalue()), {"ok": False, "errorCode": code}
                )
                login.assert_called_once()
                for path, text in old_files.items():
                    self.assertEqual(path.read_text(encoding="utf-8"), text, path)


class LogoutTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.state = base / "state"
        self.creds = base / "config" / "librelink-up.json"
        self.creds.parent.mkdir(parents=True)
        env = mock.patch.dict(
            os.environ,
            {
                "LIBRELINK_UP_CONFIG": str(self.creds),
                "LIBRELINK_UP_STATE_DIR": str(self.state),
            },
        )
        env.start()
        self.addCleanup(env.stop)

    def test_logout_removes_credentials_and_all_account_state(self):
        L.atomic_write(
            self.creds,
            json.dumps(
                {"email": "a@example.com", "password": "secret", "region": "RU"}
            ),
        )
        state_files = [
            self.state / name
            for name in (
                "librelink-up-auth.json",
                "librelink-up-cookies.txt",
                "librelink-up-cache.json",
                "librelink-up-alerts.json",
                "librelink-up-error.json",
            )
        ]
        for path in state_files:
            L.atomic_write(path, "{}")
        self.state.mkdir(parents=True, exist_ok=True)
        temp_files = [
            self.state / ".librelink-up-auth.json.tmp1",
            self.state / ".librelink-up-cookies.txt.tmp2",
        ]
        for path in temp_files:
            path.write_text("secret", encoding="utf-8")
        keep = self.state / "unrelated.txt"
        keep.write_text("keep", encoding="utf-8")
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(L.cmd_logout(), 0)
        self.assertEqual(json.loads(out.getvalue()), {"ok": True})
        for path in [self.creds] + state_files + temp_files:
            self.assertFalse(path.exists(), str(path))
        self.assertTrue(keep.exists())
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(L.cmd_account_info(), 0)
        self.assertEqual(json.loads(out.getvalue()), {"ok": False})

    def test_logout_cli_dispatch(self):
        L.atomic_write(
            self.creds,
            json.dumps(
                {"email": "a@example.com", "password": "secret", "region": "RU"}
            ),
        )
        cache = self.state / "librelink-up-cache.json"
        L.atomic_write(cache, "{}")
        helper = Path(__file__).resolve().parent.parent / "bin" / "librelink_up.py"
        env = dict(
            os.environ,
            LIBRELINK_UP_CONFIG=str(self.creds),
            LIBRELINK_UP_STATE_DIR=str(self.state),
        )
        proc = subprocess.run(
            [sys.executable, str(helper), "logout"],
            capture_output=True,
            text=True,
            timeout=10,
            env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout), {"ok": True})
        self.assertFalse(self.creds.exists())
        self.assertFalse(cache.exists())

    def test_account_info_maps_saved_host_to_region_code(self):
        L.atomic_write(
            self.creds,
            json.dumps(
                {
                    "email": "a@example.com",
                    "password": "secret",
                    "region": "api-us.libreview.io",
                }
            ),
        )
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(L.cmd_account_info(), 0)
        info = json.loads(out.getvalue())
        self.assertTrue(info["ok"])
        self.assertEqual(info["region"], "US")


class DeadlineTests(unittest.TestCase):
    def test_request_json_deadline_stops_slow_stream(self):
        clock = {"now": 100.0}

        class SlowResponse:
            headers = {}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read1(self, size):
                clock["now"] += 20.0
                return b"x"

        calls = []

        class Opener:
            def open(self, request, timeout=None):
                calls.append(timeout)
                return SlowResponse()

        with mock.patch.object(L.time, "monotonic", side_effect=lambda: clock["now"]):
            with self.assertRaises(L.ApiError) as ctx:
                L.request_json(
                    Opener(),
                    "api-eu.libreview.io",
                    "GET",
                    "/llu/connections",
                    {},
                    deadline=130.0,
                )
        self.assertEqual(ctx.exception.code, "network")
        self.assertEqual(len(calls), 1)
        self.assertLessEqual(calls[0], L.TIMEOUT_SECONDS)

    def test_request_json_expired_deadline_makes_no_request(self):
        opener = mock.Mock()
        with mock.patch.object(L.time, "monotonic", return_value=200.0):
            with self.assertRaises(L.ApiError) as ctx:
                L.request_json(
                    opener,
                    "api-eu.libreview.io",
                    "GET",
                    "/llu/connections",
                    {},
                    deadline=100.0,
                )
        self.assertEqual(ctx.exception.code, "network")
        opener.open.assert_not_called()

    def test_snapshot_end_to_end_deadline_bounds_multiple_requests(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            creds = base / "config" / "librelink-up.json"
            creds.parent.mkdir(parents=True)
            creds.write_text(
                json.dumps(
                    {"email": "user@example.com", "password": "pw", "region": "EU"}
                ),
                encoding="utf-8",
            )
            env = mock.patch.dict(
                os.environ,
                {
                    "LIBRELINK_UP_CONFIG": str(creds),
                    "LIBRELINK_UP_STATE_DIR": str(base / "state"),
                },
            )
            env.start()
            self.addCleanup(env.stop)
            clock = {"now": 100.0}
            calls = []

            def handle(request):
                path = urllib.parse.urlsplit(request.full_url).path
                calls.append(path)
                clock["now"] += 20.0
                if path == "/llu/auth/login":
                    data = login_response()
                    data["data"]["authTicket"]["expires"] = NOW + 7200
                    return FakeResponse(data)
                return FakeResponse({"status": 0, "data": [connection()]})

            with (
                mock.patch.object(L, "build_opener", return_value=FakeOpener(handle)),
                mock.patch.object(L, "load_cookies", return_value=mock.Mock()),
                mock.patch.object(L, "save_cookies"),
                mock.patch.object(L.time, "time", return_value=float(NOW)),
                mock.patch.object(
                    L.time, "monotonic", side_effect=lambda: clock["now"]
                ),
            ):
                with self.assertRaises(L.ApiError) as ctx:
                    L.build_snapshot()
            self.assertEqual(ctx.exception.code, "network")
            # The whole refresh (30 s deadline) stops after login + connections;
            # the graph request is never started even though no single request
            # came close to the 15 s per-request timeout.
            self.assertEqual(calls, ["/llu/auth/login", "/llu/connections"])

    def test_request_json_deadline_interrupts_blocking_dns_or_headers(self):
        entered = threading.Event()
        release = threading.Event()

        class BlockingOpener:
            def open(self, request, timeout=None):
                entered.set()
                release.wait(5)
                raise OSError("released")

        started = time.monotonic()
        try:
            with self.assertRaises(L.ApiError) as ctx:
                L.request_json(
                    BlockingOpener(),
                    "api-eu.libreview.io",
                    "GET",
                    "/llu/auth/login",
                    {},
                    deadline=time.monotonic() + 0.15,
                )
        finally:
            release.set()
        elapsed = time.monotonic() - started
        self.assertTrue(entered.wait(1))
        self.assertEqual(ctx.exception.code, "network")
        self.assertLess(elapsed, 1.0)


class LockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.state = base / "state"
        self.creds = base / "config" / "librelink-up.json"
        self.creds.parent.mkdir(parents=True)
        self.creds.write_text(
            json.dumps({"email": "user@example.com", "password": "pw", "region": "EU"}),
            encoding="utf-8",
        )
        os.chmod(self.creds, 0o600)
        self.env = mock.patch.dict(
            os.environ,
            {
                "LIBRELINK_UP_CONFIG": str(self.creds),
                "LIBRELINK_UP_STATE_DIR": str(self.state),
            },
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        self.state.mkdir(parents=True, exist_ok=True)
        self.fd = os.open(L.lock_path(), os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        self.addCleanup(os.close, self.fd)

    def test_fetch_lock_times_out_with_busy(self):
        started = time.monotonic()
        with mock.patch.object(L, "LOCK_TIMEOUT_SECONDS", 0.05):
            with self.assertRaises(L.ApiError) as ctx:
                with L.fetch_lock():
                    pass
        self.assertEqual(ctx.exception.code, "busy")
        self.assertLess(time.monotonic() - started, 1.0)

    def test_account_operations_report_busy_instead_of_waiting_forever(self):
        before = self.creds.read_text(encoding="utf-8")
        with mock.patch.object(L, "LOCK_TIMEOUT_SECONDS", 0.05):
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(L.cmd_logout(), 0)
            self.assertEqual(
                json.loads(out.getvalue()), {"ok": False, "errorCode": "busy"}
            )
            self.assertEqual(self.creds.read_text(encoding="utf-8"), before)

            out = io.StringIO()
            payload = json.dumps(
                {
                    "email": "new@example.com",
                    "password": "new-pw",
                    "region": "RU",
                    "patientId": "",
                }
            )
            with mock.patch("sys.stdin", io.StringIO(payload + "\n")):
                with redirect_stdout(out):
                    self.assertEqual(L.cmd_save_credentials(), 0)
            self.assertEqual(
                json.loads(out.getvalue()), {"ok": False, "errorCode": "busy"}
            )
            self.assertEqual(self.creds.read_text(encoding="utf-8"), before)

        with mock.patch.object(L, "build_snapshot", return_value={"ok": True}) as build:
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(L.cmd_fetch(), 0)
            build.assert_called_once()
            self.assertEqual(json.loads(out.getvalue()), {"ok": True})


class ConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.state = base / "state"
        self.creds = base / "config" / "librelink-up.json"
        self.creds.parent.mkdir(parents=True)
        self.creds.write_text(
            json.dumps({"email": "user@example.com", "password": "pw", "region": "EU"}),
            encoding="utf-8",
        )
        os.chmod(self.creds, 0o600)
        env = mock.patch.dict(
            os.environ,
            {
                "LIBRELINK_UP_CONFIG": str(self.creds),
                "LIBRELINK_UP_STATE_DIR": str(self.state),
            },
        )
        env.start()
        self.addCleanup(env.stop)
        self.state.mkdir(parents=True, exist_ok=True)

    def test_fetch_does_not_hold_account_lock_while_network_is_blocked(self):
        entered = threading.Event()
        release = threading.Event()

        class BlockingOpener:
            def open(self, request, timeout=None):
                entered.set()
                release.wait(5)
                raise OSError("released")

        events = []
        original_emit = L.emit

        def route_emit(payload):
            if threading.current_thread() is threading.main_thread():
                original_emit(payload)
            else:
                events.append(payload)

        with (
            mock.patch.object(L, "build_opener", return_value=BlockingOpener()),
            mock.patch.object(L, "emit", side_effect=route_emit),
        ):
            fetch = threading.Thread(target=L.cmd_fetch)
            fetch.start()
            try:
                self.assertTrue(entered.wait(2), "fetch did not start")
                started = time.monotonic()
                out = io.StringIO()
                with redirect_stdout(out):
                    self.assertEqual(L.cmd_logout(), 0)
                elapsed = time.monotonic() - started
                self.assertEqual(json.loads(out.getvalue()), {"ok": True})
                self.assertLess(elapsed, 1.0)
                self.assertFalse(self.creds.exists())
            finally:
                release.set()
                fetch.join(2)
        self.assertFalse(fetch.is_alive())
        self.assertEqual(events, [{"ok": False, "errorCode": "network"}])
        self.assertFalse(L.cache_path().exists())
        self.assertFalse(L.auth_path().exists())
        self.assertFalse(L.cookie_path().exists())

    def test_stale_fetch_discards_result_after_credentials_change(self):
        entered = threading.Event()
        release = threading.Event()
        calls = []

        def handle(request):
            path = urllib.parse.urlsplit(request.full_url).path
            calls.append(path)
            if path == "/llu/auth/login":
                if not entered.is_set():
                    entered.set()
                    release.wait(5)
                data = login_response()
                data["data"]["authTicket"]["expires"] = NOW + 7200
                return FakeResponse(data)
            if path.endswith("/graph"):
                return FakeResponse(
                    {"status": 0, "data": {"connection": connection(), "graphData": []}}
                )
            return FakeResponse({"status": 0, "data": [connection()]})

        events = []
        original_emit = L.emit

        def route_emit(payload):
            if threading.current_thread() is threading.main_thread():
                original_emit(payload)
            else:
                events.append(payload)

        with (
            mock.patch.object(L, "build_opener", return_value=FakeOpener(handle)),
            mock.patch.object(L, "load_cookies", return_value=mock.Mock()),
            mock.patch.object(L.time, "time", return_value=float(NOW)),
            mock.patch.object(L, "emit", side_effect=route_emit),
        ):
            fetch = threading.Thread(target=L.cmd_fetch)
            fetch.start()
            try:
                self.assertTrue(entered.wait(2), "fetch did not start")
                payload = json.dumps(
                    {
                        "email": "new@example.com",
                        "password": "new-pw",
                        "region": "RU",
                        "patientId": "",
                    }
                )
                out = io.StringIO()
                with (
                    mock.patch.object(
                        L, "login", return_value=verified_auth("new-verified")
                    ),
                    mock.patch("sys.stdin", io.StringIO(payload + "\n")),
                    redirect_stdout(out),
                ):
                    self.assertEqual(L.cmd_save_credentials(), 0)
                self.assertEqual(json.loads(out.getvalue()), {"ok": True})
            finally:
                release.set()
                fetch.join(2)
        self.assertFalse(fetch.is_alive())
        self.assertEqual(calls, ["/llu/auth/login"])
        self.assertEqual(events, [{"ok": False, "errorCode": "auth"}])
        self.assertFalse(L.cache_path().exists())
        saved = json.loads(self.creds.read_text(encoding="utf-8"))
        self.assertEqual(saved["email"], "new@example.com")
        auth = json.loads(L.auth_path().read_text(encoding="utf-8"))
        self.assertEqual(auth["token"], "new-verified")
        self.assertEqual(auth["sessionId"], saved["sessionId"])
        self.assertTrue(L.cookie_path().exists())

    def test_fetch_lock_wait_stays_within_deadline(self):
        self.state.mkdir(parents=True, exist_ok=True)
        fd = os.open(L.lock_path(), os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:

            def handle(request):
                path = urllib.parse.urlsplit(request.full_url).path
                if path == "/llu/auth/login":
                    data = login_response()
                    data["data"]["authTicket"]["expires"] = NOW + 7200
                    return FakeResponse(data)
                if path.endswith("/graph"):
                    return FakeResponse(
                        {
                            "status": 0,
                            "data": {"connection": connection(), "graphData": []},
                        }
                    )
                return FakeResponse({"status": 0, "data": [connection()]})

            out = io.StringIO()
            with (
                mock.patch.object(L, "build_opener", return_value=FakeOpener(handle)),
                mock.patch.object(L, "load_cookies", return_value=mock.Mock()),
                mock.patch.object(L.time, "time", return_value=float(NOW)),
                mock.patch.object(L, "FETCH_DEADLINE_SECONDS", 0.25),
            ):
                started = time.monotonic()
                with redirect_stdout(out):
                    self.assertEqual(L.cmd_fetch(), 0)
                elapsed = time.monotonic() - started
            self.assertLess(elapsed, 0.8)
            self.assertEqual(
                json.loads(out.getvalue()), {"ok": False, "errorCode": "busy"}
            )
            self.assertFalse(L.cache_path().exists())
            self.assertFalse(L.auth_path().exists())
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)


class VersionTests(unittest.TestCase):
    def test_normalize_version_accepts_only_semver(self):
        self.assertEqual(L.normalize_version("4.20.1"), "4.20.1")
        self.assertEqual(L.normalize_version(" 4.20.1 "), "4.20.1")
        self.assertEqual(L.normalize_version("bad"), L.API_VERSION)
        self.assertEqual(L.normalize_version(None, "4.16.0"), "4.16.0")

    def test_build_snapshot_accepts_version_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            creds = base / "config" / "librelink-up.json"
            creds.parent.mkdir(parents=True)
            creds.write_text(
                json.dumps(
                    {"email": "user@example.com", "password": "pw", "region": "EU"}
                ),
                encoding="utf-8",
            )
            env = mock.patch.dict(
                os.environ,
                {
                    "LIBRELINK_UP_CONFIG": str(creds),
                    "LIBRELINK_UP_STATE_DIR": str(base / "state"),
                },
            )
            env.start()
            self.addCleanup(env.stop)
            versions = []

            def handle(request):
                versions.append(request.get_header("Version"))
                path = urllib.parse.urlsplit(request.full_url).path
                if path == "/llu/auth/login":
                    data = login_response()
                    data["data"]["authTicket"]["expires"] = NOW + 7200
                    return FakeResponse(data)
                if path.endswith("/graph"):
                    return FakeResponse(
                        {
                            "status": 0,
                            "data": {"connection": connection(), "graphData": []},
                        }
                    )
                return FakeResponse({"status": 0, "data": [connection()]})

            with (
                mock.patch.object(L, "build_opener", return_value=FakeOpener(handle)),
                mock.patch.object(L, "load_cookies", return_value=mock.Mock()),
                mock.patch.object(L.time, "time", return_value=float(NOW)),
            ):
                snapshot = L.build_snapshot(version_override="4.21.0")
            self.assertTrue(snapshot["ok"])
            self.assertEqual(versions, ["4.21.0", "4.21.0", "4.21.0"])
            self.assertTrue(L.cache_path().exists())
            saved = json.loads(creds.read_text(encoding="utf-8"))
            self.assertNotIn("version", saved)

    def test_fetch_cli_passes_version_override(self):
        with mock.patch.object(L, "cmd_fetch", return_value=0) as cmd_fetch:
            self.assertEqual(L.main(["fetch", "--version", "4.21.0"]), 0)
            cmd_fetch.assert_called_once_with("4.21.0")


class CookieFileTests(unittest.TestCase):
    def test_load_cookies_ignores_binary_and_oversized_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cookies.txt"
            path.write_bytes(b"\xff\xfe\x00bad")
            self.assertEqual(len(list(L.load_cookies(path))), 0)
            target = L.http.cookiejar.MozillaCookieJar(str(path))
            self.assertFalse(L._replace_cookie_jar_from_file(target, path))

            path.write_bytes(b"x" * (L.MAX_COOKIE_FILE_BYTES + 1))
            self.assertEqual(len(list(L.load_cookies(path))), 0)
            target = L.http.cookiejar.MozillaCookieJar(str(path))
            self.assertFalse(L._replace_cookie_jar_from_file(target, path))


if __name__ == "__main__":
    unittest.main()
