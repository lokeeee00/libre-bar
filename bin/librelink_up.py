#!/usr/bin/env python3
"""LibreLink Up bridge for the io.github.lokeeee00.librelink Omarchy shell plugin.

Reads credentials from a private config file, talks to the official LibreLink
Up HTTPS API, and prints one bounded JSON snapshot to stdout. It never prints
the account email, password, token, cookies, or raw upstream messages.

  librelink_up.py configure   # save credentials (mode 0600)
  librelink_up.py fetch       # refresh auth if needed and print snapshot
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import gzip
import hashlib
import http.cookiejar
import io
import json
import math
import os
import re
import secrets
import socket
import stat
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API_VERSION = "4.16.0"
PRODUCT = "llu.ios"
USER_AGENT = (
    "Mozilla/5.0 (iPhone; CPU OS 17_4.1 like Mac OS X) "
    "AppleWebKit/536.26 (KHTML, like Gecko) Version/17.4.1 "
    "Mobile/10A5355d Safari/8536.25"
)
MGDL_PER_MMOL = 18.0182
DEFAULT_LOW_MGDL = 70
DEFAULT_HIGH_MGDL = 180
TIMEOUT_SECONDS = 15
FETCH_DEADLINE_SECONDS = 30
LOCK_TIMEOUT_SECONDS = 5
LOCK_POLL_SECONDS = 0.05
MAX_RESPONSE_BYTES = 2_000_000
MAX_CONFIG_BYTES = 65_536
MAX_GRAPH_POINTS = 400
MAX_RAW_GRAPH_POINTS = 2_000
GRAPH_WINDOW_SECONDS = 24 * 3600
MAX_NAME_LENGTH = 80

REGION_HOSTS = {
    "AE": "api-ae.libreview.io",
    "AP": "api-ap.libreview.io",
    "AU": "api-au.libreview.io",
    "CA": "api-ca.libreview.io",
    "DE": "api-de.libreview.io",
    "EU": "api-eu.libreview.io",
    "EU2": "api-eu2.libreview.io",
    "FR": "api-fr.libreview.io",
    "JP": "api-jp.libreview.io",
    "US": "api-us.libreview.io",
    "LA": "api-la.libreview.io",
    "RU": "api.libreview.ru",
    "CN": "api-cn.myfreestyle.cn",
}
ALLOWED_HOSTS = frozenset(REGION_HOSTS.values())
HOST_REGIONS = {host: code for code, host in REGION_HOSTS.items()}
DEFAULT_HOST = REGION_HOSTS["EU"]
PATIENT_ID_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
SESSION_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def normalize_version(value, fallback: str = API_VERSION) -> str:
    if isinstance(value, str):
        version = value.strip()
        if VERSION_RE.match(version):
            return version
    return fallback


CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
SPACE_RE = re.compile(r"\s+")


class ApiError(Exception):
    def __init__(self, code: str, http_status: int | None = None):
        super().__init__(code)
        self.code = code
        self.http_status = http_status


# ---- Paths -----------------------------------------------------------------


def config_home() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))


def credentials_path() -> Path:
    override = os.environ.get("LIBRELINK_UP_CONFIG")
    return (
        Path(override) if override else config_home() / "omarchy" / "librelink-up.json"
    )


def state_dir() -> Path:
    override = os.environ.get("LIBRELINK_UP_STATE_DIR")
    if override:
        return Path(override)
    base = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state"))
    return base / "omarchy"


def auth_path() -> Path:
    return state_dir() / "librelink-up-auth.json"


def cookie_path() -> Path:
    return state_dir() / "librelink-up-cookies.txt"


def cache_path() -> Path:
    return state_dir() / "librelink-up-cache.json"


def alert_path() -> Path:
    return state_dir() / "librelink-up-alerts.json"


def meta_path() -> Path:
    return state_dir() / "librelink-up-meta.json"


def _fsync_directory(path: Path) -> None:
    try:
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        dir_fd = os.open(str(path), flags)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        try:
            os.close(dir_fd)
        except OSError:
            pass


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        dir=str(path.parent), prefix="." + path.name + ".tmp-", text=True
    )
    tmp_path: Path | None = Path(tmp)
    try:
        os.fchmod(fd, 0o600)
        handle = os.fdopen(fd, "w", encoding="utf-8")
        fd = -1
        with handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        tmp_path = None
        _fsync_directory(path.parent)
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def new_session_id() -> str:
    return secrets.token_hex(16)


# ---- Validation helpers ----------------------------------------------------


def emit(payload: dict) -> None:
    sys.stdout.write(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
    )


def sanitize_name(value) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = CONTROL_RE.sub(" ", value)
    cleaned = SPACE_RE.sub(" ", cleaned).strip()
    return cleaned[:MAX_NAME_LENGTH]


def valid_number(value, low: float, high: float) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return low <= value <= high
    if isinstance(value, float):
        return math.isfinite(value) and low <= value <= high
    return False


def read_bounded_text(path: Path, limit: int) -> str:
    with path.open("rb") as handle:
        raw = handle.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("file too large")
    return raw.decode("utf-8")


def resolve_host(region) -> str:
    if isinstance(region, str):
        value = region.strip()
        if value.upper() in REGION_HOSTS:
            return REGION_HOSTS[value.upper()]
        if value.lower() in ALLOWED_HOSTS:
            return value.lower()
    return DEFAULT_HOST


def parse_factory_timestamp(value) -> int | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > 40:
        return None
    for fmt in ("%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y %H:%M:%S"):
        try:
            parsed = datetime.strptime(text.upper(), fmt).replace(tzinfo=timezone.utc)
            return int(parsed.timestamp())
        except ValueError:
            continue
    return None


def _config_from_data(data: dict) -> dict:
    email = data.get("email")
    password = data.get("password")
    if not isinstance(email, str) or not email.strip() or len(email) > 254:
        raise ApiError("missing_credentials")
    if not isinstance(password, str) or not password or len(password) > 512:
        raise ApiError("missing_credentials")
    patient_id = data.get("patientId")
    if not isinstance(patient_id, str) or not PATIENT_ID_RE.match(patient_id):
        patient_id = ""
    version = normalize_version(data.get("version"))
    config = {
        "email": email.strip(),
        "password": password,
        "region": resolve_host(data.get("region")),
        "patientId": patient_id,
        "version": version,
    }
    session_id = data.get("sessionId")
    if isinstance(session_id, str) and SESSION_ID_RE.match(session_id):
        config["sessionId"] = session_id
    return config


def load_config_record() -> tuple[dict, dict]:
    path = credentials_path()
    try:
        raw = read_bounded_text(path, MAX_CONFIG_BYTES)
        data = json.loads(raw)
    except (OSError, ValueError, UnicodeDecodeError, TypeError):
        raise ApiError("missing_credentials")
    if not isinstance(data, dict):
        raise ApiError("missing_credentials")
    return _config_from_data(data), data


def load_config() -> dict:
    config, _ = load_config_record()
    return config


def email_hash(email: str) -> str:
    return hashlib.sha256(email.strip().lower().encode("utf-8")).hexdigest()


def config_fingerprint(config: dict) -> str:
    payload = json.dumps(
        config, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def current_config_fingerprint() -> str | None:
    try:
        return config_fingerprint(load_config())
    except ApiError:
        return None


# ---- Auth cache and cookies ------------------------------------------------


def read_auth(
    path: Path,
    expected_email_hash: str,
    expected_session_id: str | None = None,
    allow_legacy: bool = False,
) -> dict | None:
    try:
        data = json.loads(read_bounded_text(path, MAX_CONFIG_BYTES))
    except (OSError, ValueError, UnicodeDecodeError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    token = data.get("token")
    user_id = data.get("userId")
    expires = data.get("expires")
    host = data.get("host")
    stored_hash = data.get("emailHash")
    stored_session = data.get("sessionId")
    if not isinstance(token, str) or not token or len(token) > 4096:
        return None
    if not isinstance(user_id, str) or not user_id or len(user_id) > 128:
        return None
    if not valid_number(expires, 0, 10**12) or expires <= time.time() + 60:
        return None
    if host not in ALLOWED_HOSTS or stored_hash != expected_email_hash:
        return None
    if expected_session_id is not None:
        if stored_session is None:
            if not allow_legacy:
                return None
        elif stored_session != expected_session_id:
            return None
    elif stored_session is not None and (
        not isinstance(stored_session, str) or not SESSION_ID_RE.match(stored_session)
    ):
        return None
    obtained_at = data.get("obtainedAt")
    if not valid_number(obtained_at, 0, 10**20):
        obtained_at = 0
    return {
        "token": token,
        "userId": user_id,
        "expires": int(expires),
        "host": host,
        "sessionId": stored_session,
        "obtainedAt": int(obtained_at),
    }


def write_auth(
    path: Path, auth: dict, digest: str, session_id: str | None = None
) -> None:
    payload = {
        "token": auth["token"],
        "userId": auth["userId"],
        "expires": auth["expires"],
        "host": auth["host"],
        "emailHash": digest,
    }
    actual_session = session_id or auth.get("sessionId")
    if isinstance(actual_session, str) and SESSION_ID_RE.match(actual_session):
        payload["sessionId"] = actual_session
    obtained_at = auth.get("obtainedAt")
    if valid_number(obtained_at, 0, 10**20) and obtained_at > 0:
        payload["obtainedAt"] = int(obtained_at)
    atomic_write(
        path,
        json.dumps(payload, separators=(",", ":")),
    )


def load_cookies(path: Path) -> http.cookiejar.MozillaCookieJar:
    jar = http.cookiejar.MozillaCookieJar(str(path))
    if path.exists():
        try:
            jar.load(ignore_discard=True, ignore_expires=True)
        except (OSError, http.cookiejar.LoadError):
            pass
    return jar


def save_cookies(jar: http.cookiejar.MozillaCookieJar, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        dir=str(path.parent), prefix="." + path.name + ".tmp-", text=True
    )
    tmp_path: Path | None = Path(tmp)
    try:
        os.fchmod(fd, 0o600)
        os.close(fd)
        fd = -1
        jar.save(tmp, ignore_discard=True, ignore_expires=True)
        os.chmod(tmp, 0o600)
        with open(tmp, "rb") as handle:
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        tmp_path = None
        _fsync_directory(path.parent)
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


# ---- HTTPS client ----------------------------------------------------------


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse redirects that leave the allowlisted LibreLink Up hosts."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urllib.parse.urlsplit(newurl)
        if parsed.scheme != "https" or parsed.hostname not in ALLOWED_HOSTS:
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def build_opener(jar: http.cookiejar.CookieJar) -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(jar),
        SafeRedirectHandler(),
    )


def api_headers(
    version: str, token: str | None = None, user_id: str | None = None
) -> dict:
    headers = {
        "User-Agent": USER_AGENT,
        "Content-Type": "application/json;charset=UTF-8",
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
        "version": version,
        "product": PRODUCT,
    }
    if token:
        headers["Authorization"] = "Bearer " + token
    if user_id:
        headers["account-id"] = hashlib.sha256(str(user_id).encode("utf-8")).hexdigest()
    return headers


def require_time_left(deadline: float | None) -> float | None:
    """Raise a network timeout once the whole refresh deadline has passed."""
    if deadline is None:
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ApiError("network")
    return remaining


def lock_wait(deadline: float | None, cap: float | None = None) -> float:
    """Bound a lock wait by both LOCK_TIMEOUT_SECONDS and the fetch deadline."""
    limit = LOCK_TIMEOUT_SECONDS if cap is None else min(LOCK_TIMEOUT_SECONDS, cap)
    if deadline is None:
        return limit
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ApiError("network")
    return min(limit, remaining)


def set_read_timeout(response, timeout: float) -> None:
    """Best-effort shrink of the socket timeout for the remaining deadline."""
    try:
        response.fp.raw._sock.settimeout(max(0.1, timeout))
    except Exception:
        pass


def request_json(
    opener,
    host: str,
    method: str,
    path: str,
    headers: dict,
    payload: dict | None = None,
    deadline: float | None = None,
) -> dict:
    if host not in ALLOWED_HOSTS:
        raise ApiError("unexpected")
    remaining = require_time_left(deadline)
    timeout = (
        TIMEOUT_SECONDS
        if remaining is None
        else max(0.1, min(TIMEOUT_SECONDS, remaining))
    )
    url = "https://" + host + path
    body = None
    if payload is not None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(url, data=body, method=method, headers=headers)
    outcome: dict = {}

    def perform() -> None:
        try:
            with opener.open(request, timeout=timeout) as response:
                length = response.headers.get("Content-Length")
                if length and length.isdigit() and int(length) > MAX_RESPONSE_BYTES:
                    raise ApiError("invalid_response")
                chunks = []
                total = 0
                reader = getattr(response, "read1", None)
                while True:
                    remaining = require_time_left(deadline)
                    if remaining is not None:
                        set_read_timeout(response, min(TIMEOUT_SECONDS, remaining))
                    if reader is not None:
                        chunk = reader(65536)
                    else:
                        chunk = response.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_RESPONSE_BYTES:
                        raise ApiError("invalid_response")
                    chunks.append(chunk)
                    if reader is None and len(chunk) < 65536:
                        break
                outcome["raw"] = b"".join(chunks)
                outcome["encoding"] = (
                    response.headers.get("Content-Encoding") or ""
                ).lower()
        except BaseException as error:
            outcome["error"] = error

    # DNS resolution, connect and response headers are blocking C calls that
    # socket timeouts do not interrupt reliably. Run the request in a daemon
    # thread and wait only until the end-to-end deadline: a stuck call can
    # then neither overrun the deadline nor keep the helper process alive.
    worker = threading.Thread(target=perform, daemon=True)
    worker.start()
    if deadline is not None:
        worker.join(max(0.0, deadline - time.monotonic()))
        if worker.is_alive():
            raise ApiError("network")
    else:
        worker.join()

    error = outcome.get("error")
    if error is not None:
        if isinstance(error, urllib.error.HTTPError):
            status = error.code
            try:
                error.close()
            except Exception:
                pass
            if status == 429:
                raise ApiError("rate_limited", status)
            if status in (401, 403):
                raise ApiError("auth", status)
            if status == 404:
                raise ApiError("no_connection", status)
            raise ApiError("unexpected", status)
        if isinstance(error, ApiError):
            raise error
        if isinstance(
            error,
            (urllib.error.URLError, TimeoutError, socket.timeout, OSError, ValueError),
        ):
            raise ApiError("network")
        raise ApiError("unexpected")

    raw = outcome.get("raw", b"")
    encoding = outcome.get("encoding", "")
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ApiError("invalid_response")
    if encoding == "gzip":
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as compressed:
                raw = compressed.read(MAX_RESPONSE_BYTES + 1)
        except (OSError, EOFError):
            raise ApiError("invalid_response")
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ApiError("invalid_response")
    require_time_left(deadline)
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise ApiError("invalid_response")
    if not isinstance(parsed, dict):
        raise ApiError("invalid_response")
    return parsed


# ---- LibreLink Up flow -----------------------------------------------------


def login(opener, config: dict, start_host: str, deadline: float | None = None) -> dict:
    host = start_host
    for attempt in range(2):
        try:
            response = request_json(
                opener,
                host,
                "POST",
                "/llu/auth/login",
                api_headers(config["version"]),
                {"email": config["email"], "password": config["password"]},
                deadline=deadline,
            )
        except ApiError as error:
            if error.http_status == 401:
                raise ApiError("bad_credentials", error.http_status)
            raise
        if not isinstance(response, dict):
            raise ApiError("invalid_response")
        status = response.get("status")
        data = response.get("data")
        if status == 0 and isinstance(data, dict):
            region = data.get("region")
            if data.get("redirect") is True and isinstance(region, str):
                target = REGION_HOSTS.get(region.strip().upper())
                if target and target != host and attempt == 0:
                    host = target
                    continue
                raise ApiError("invalid_response")
            ticket = data.get("authTicket")
            user = data.get("user")
            if not isinstance(ticket, dict) or not isinstance(user, dict):
                raise ApiError("invalid_response")
            token = ticket.get("token")
            user_id = user.get("id")
            if isinstance(user_id, (int, float)) and not isinstance(user_id, bool):
                user_id = str(int(user_id))
            if not isinstance(token, str) or not token or len(token) > 4096:
                raise ApiError("invalid_response")
            if not isinstance(user_id, str) or not user_id or len(user_id) > 128:
                raise ApiError("invalid_response")
            now = int(time.time())
            expires = ticket.get("expires")
            if not valid_number(expires, 0, 10**12):
                duration = ticket.get("duration")
                expires = (
                    now + int(duration)
                    if valid_number(duration, 0, 10**8)
                    else now + 3600
                )
            return {
                "token": token,
                "userId": user_id,
                "expires": int(expires),
                "host": host,
                "obtainedAt": int(time.time_ns()),
            }
        if status == 2:
            raise ApiError("bad_credentials")
        if status == 429:
            raise ApiError("rate_limited")
        if status in (401, 403):
            raise ApiError("auth")
        raise ApiError("unexpected")

    raise ApiError("unexpected")


def parse_glucose_point(raw: dict, now: int) -> dict | None:
    if not isinstance(raw, dict):
        return None
    mgdl = raw.get("ValueInMgPerDl")
    if not valid_number(mgdl, 10, 1000):
        return None
    timestamp = parse_factory_timestamp(raw.get("FactoryTimestamp"))
    if timestamp is None or timestamp < 1577836800 or timestamp > now + 600:
        return None
    arrow = raw.get("TrendArrow")
    if valid_number(arrow, 1, 5):
        arrow = int(arrow)
    else:
        arrow = 0
    return {
        "t": int(timestamp),
        "mgdl": round(float(mgdl), 1),
        "trendArrow": arrow,
        "isHigh": raw.get("isHigh") is True,
        "isLow": raw.get("isLow") is True,
    }


def normalize_target(value, fallback: int) -> int:
    if not valid_number(value, 0, 10_000) or value <= 0:
        return fallback
    mgdl = float(value)
    if mgdl < 30:
        mgdl *= MGDL_PER_MMOL
    if mgdl < 30 or mgdl > 600:
        return fallback
    return round(mgdl)


def pick_connection(connections, wanted_patient_id: str) -> dict:
    if not isinstance(connections, list) or not connections or len(connections) > 200:
        raise ApiError("no_connection")
    valid = [
        item
        for item in connections
        if isinstance(item, dict)
        and isinstance(item.get("patientId"), str)
        and PATIENT_ID_RE.match(item["patientId"])
    ]
    if wanted_patient_id:
        for item in valid:
            if item["patientId"] == wanted_patient_id:
                return item
        raise ApiError("no_connection")
    if not valid:
        raise ApiError("no_connection")
    return valid[0]


def _read_cache_snapshot(path: Path) -> dict | None:
    try:
        data = json.loads(read_bounded_text(path, MAX_CONFIG_BYTES))
    except (OSError, ValueError, UnicodeDecodeError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _valid_cached_snapshot(data: dict, now: int) -> bool:
    if data.get("ok") is not True:
        return False
    patient = data.get("patient")
    current = data.get("current")
    if not isinstance(patient, dict) or not isinstance(current, dict):
        return False
    patient_id = patient.get("patientId")
    if not isinstance(patient_id, str) or not PATIENT_ID_RE.match(patient_id):
        return False
    if not valid_number(current.get("mgdl"), 10, 1000):
        return False
    timestamp = current.get("timestamp")
    if not valid_number(timestamp, 1577836800, now + 600):
        return False
    if not isinstance(data.get("graph"), list):
        return False
    return True


def allocate_fetch_seq(session_id: str) -> int:
    """Allocate a session-monotonic ordinal under the account lock."""
    path = meta_path()
    next_seq = 1
    existing = _read_cache_snapshot(path)
    if (
        existing is not None
        and existing.get("sessionId") == session_id
        and valid_number(existing.get("nextFetchSeq"), 1, 10**15)
    ):
        next_seq = int(existing["nextFetchSeq"])
    seq = next_seq
    atomic_write(
        path,
        json.dumps(
            {"sessionId": session_id, "nextFetchSeq": seq + 1},
            separators=(",", ":"),
        ),
    )
    return seq


_INTERNAL_SNAPSHOT_KEYS = ("_sessionId", "_fetchSeq")


def public_snapshot(snapshot: dict) -> dict:
    return {
        key: value
        for key, value in snapshot.items()
        if key not in _INTERNAL_SNAPSHOT_KEYS
    }


def build_snapshot(version_override=None, deadline=None) -> dict:
    if deadline is None:
        deadline = time.monotonic() + FETCH_DEADLINE_SECONDS
    require_time_left(deadline)
    auth_file = auth_path()
    cookies_file = cookie_path()
    cache_file = cache_path()

    # Capture the account session, migrate legacy configs once, adopt a legacy
    # auth cache only during that migration, and allocate a start ordinal. All
    # of this happens under a short lock; the network runs unlocked.
    with fetch_lock(wait_seconds=lock_wait(deadline), deadline=deadline):
        require_time_left(deadline)
        # Any temp file present while we hold the account lock is a remnant of
        # a killed helper; remove only our own known temp names.
        stale_errors: list[OSError] = []
        _cleanup_temp_entries(
            state_dir(),
            (
                auth_file.name,
                cookies_file.name,
                cache_file.name,
                alert_path().name,
                meta_path().name,
            ),
            stale_errors,
        )
        _cleanup_temp_entries(
            credentials_path().parent,
            (credentials_path().name,),
            stale_errors,
        )
        config, raw_config = load_config_record()
        config["version"] = normalize_version(version_override, config["version"])
        migrated = False
        if "sessionId" not in config:
            config["sessionId"] = new_session_id()
            raw_config["sessionId"] = config["sessionId"]
            atomic_write(
                credentials_path(),
                json.dumps(raw_config, indent=2, ensure_ascii=False) + "\n",
            )
            migrated = True
        session_id = config["sessionId"]
        fingerprint = config_fingerprint(config)
        digest = email_hash(config["email"])
        fetch_seq = allocate_fetch_seq(session_id)
        stored_auth = read_auth(
            auth_file, digest, session_id, allow_legacy=migrated
        )
        if stored_auth is not None and stored_auth.get("sessionId") != session_id:
            write_auth(auth_file, stored_auth, digest, session_id)
            stored_auth["sessionId"] = session_id

    now = int(time.time())

    def ensure_same_credentials() -> dict:
        """Abort a fetch whose account session was signed out or replaced."""
        try:
            current, _ = load_config_record()
        except ApiError:
            raise ApiError("missing_credentials")
        current["version"] = normalize_version(
            version_override, current["version"]
        )
        if (
            current.get("sessionId") != session_id
            or config_fingerprint(current) != fingerprint
        ):
            raise ApiError("auth")
        return current

    jar = load_cookies(cookies_file)
    opener = build_opener(jar)
    auth = stored_auth

    def reload_cookies_from_disk() -> None:
        if not isinstance(jar, http.cookiejar.MozillaCookieJar):
            return
        if not cookies_file.exists():
            return
        try:
            jar.load(str(cookies_file), ignore_discard=True, ignore_expires=True)
        except (OSError, http.cookiejar.LoadError):
            pass

    def load_current_auth_locked() -> dict | None:
        ensure_same_credentials()
        require_time_left(deadline)
        return read_auth(auth_file, digest, session_id)

    def ensure_login() -> dict:
        """Serialize logins across processes without holding the account lock
        during the network request."""
        nonlocal auth
        require_time_left(deadline)
        with login_lock(deadline):
            # Another fetch may have refreshed the token while we waited.
            with fetch_lock(wait_seconds=lock_wait(deadline), deadline=deadline):
                current = load_current_auth_locked()
            if current is not None:
                auth = current
                reload_cookies_from_disk()
                return auth
            require_time_left(deadline)
            fresh = login(
                opener, config, config["region"], deadline=deadline
            )
            with fetch_lock(wait_seconds=lock_wait(deadline), deadline=deadline):
                ensure_same_credentials()
                require_time_left(deadline)
                existing = read_auth(auth_file, digest, session_id)
                if (
                    existing is not None
                    and existing.get("obtainedAt", 0) > fresh.get("obtainedAt", 0)
                ):
                    auth = existing
                    return auth
                save_cookies(jar, cookies_file)
                write_auth(auth_file, fresh, digest, session_id)
            auth = fresh
            return auth

    def invalidate_auth_if_matches(failed: dict) -> dict | None:
        """Remove the cached session only if it still belongs to the token
        that received 401/403. Return a newer concurrent auth if one exists."""
        with fetch_lock(wait_seconds=lock_wait(deadline), deadline=deadline):
            ensure_same_credentials()
            current = read_auth(auth_file, digest, session_id)
            if current is None:
                return None
            if (
                current["token"] != failed["token"]
                or current["host"] != failed["host"]
                or current.get("obtainedAt", 0) != failed.get("obtainedAt", 0)
            ):
                return current
            require_time_left(deadline)
            errors: list[OSError] = []
            for path in (auth_file, cookies_file):
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
                except OSError as error:
                    errors.append(error)
            if errors:
                raise ApiError("unexpected")
            return None

    def get_authenticated(path: str):
        nonlocal auth
        for attempt in range(2):
            ensure_same_credentials()
            if auth is None:
                ensure_login()
            failed = auth
            try:
                response = request_json(
                    opener,
                    failed["host"],
                    "GET",
                    path,
                    api_headers(
                        config["version"], failed["token"], failed["userId"]
                    ),
                    deadline=deadline,
                )
            except ApiError as error:
                if error.http_status not in (401, 403):
                    raise
                response = {"status": error.http_status}
            status = response.get("status")
            if status == 0:
                return response.get("data")
            if status in (2, 401, 403):
                current = invalidate_auth_if_matches(failed)
                if current is not None and (
                    current.get("token") != failed.get("token")
                    or current.get("obtainedAt", 0) != failed.get("obtainedAt", 0)
                ):
                    auth = current
                    reload_cookies_from_disk()
                    if attempt == 0:
                        continue
                    raise ApiError("auth")
                if attempt == 0:
                    auth = None
                    ensure_login()
                    continue
                raise ApiError("auth")
            if status == 429:
                raise ApiError("rate_limited")
            raise ApiError("unexpected")
        raise ApiError("auth")

    connections = get_authenticated("/llu/connections")
    selected = pick_connection(connections, config["patientId"])
    patient_id = selected["patientId"]
    graph_data = get_authenticated(
        "/llu/connections/" + urllib.parse.quote(patient_id, safe="") + "/graph"
    )
    if not isinstance(graph_data, dict):
        raise ApiError("invalid_response")

    graph_connection = graph_data.get("connection")
    if not isinstance(graph_connection, dict):
        graph_connection = selected

    raw_points = graph_data.get("graphData")
    if raw_points is None:
        raw_points = []
    if not isinstance(raw_points, list) or len(raw_points) > MAX_RAW_GRAPH_POINTS:
        raise ApiError("invalid_response")

    points = []
    for raw in raw_points:
        point = parse_glucose_point(raw, now)
        if point is not None:
            points.append(point)

    latest_raw = graph_connection.get("glucoseMeasurement")
    if not isinstance(latest_raw, dict):
        latest_raw = selected.get("glucoseMeasurement")
    current = (
        parse_glucose_point(latest_raw, now) if isinstance(latest_raw, dict) else None
    )
    if current is None and points:
        current = max(points, key=lambda item: item["t"])
    if current is None:
        raise ApiError("no_connection")

    # Merge graphData with the latest measurement, bound it to the last 24 h,
    # and keep at most MAX_GRAPH_POINTS points so the UI cache stays small.
    by_timestamp = {}
    for point in points:
        if now - GRAPH_WINDOW_SECONDS - 60 <= point["t"] <= now + 600:
            by_timestamp[point["t"]] = point["mgdl"]
    if now - GRAPH_WINDOW_SECONDS - 60 <= current["t"] <= now + 600:
        by_timestamp[current["t"]] = current["mgdl"]
    graph = [
        {"t": timestamp, "mgdl": by_timestamp[timestamp]}
        for timestamp in sorted(by_timestamp)[-MAX_GRAPH_POINTS:]
    ]

    low = normalize_target(graph_connection.get("targetLow"), DEFAULT_LOW_MGDL)
    high = normalize_target(graph_connection.get("targetHigh"), DEFAULT_HIGH_MGDL)
    if low >= high:
        low, high = DEFAULT_LOW_MGDL, DEFAULT_HIGH_MGDL

    name = sanitize_name(
        " ".join(
            part
            for part in (
                graph_connection.get("firstName"),
                graph_connection.get("lastName"),
            )
            if isinstance(part, str) and part.strip()
        )
    )

    snapshot = {
        "ok": True,
        "fetchedAt": now,
        "patient": {"name": name, "patientId": patient_id},
        "current": {
            "mgdl": current["mgdl"],
            "trendArrow": current["trendArrow"],
            "timestamp": current["t"],
            "isHigh": current["isHigh"],
            "isLow": current["isLow"],
        },
        "targetLowMgdl": low,
        "targetHighMgdl": high,
        "graph": graph,
        "_sessionId": session_id,
        "_fetchSeq": fetch_seq,
    }
    serialized = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))
    # Commit cookies and the reading together under a short lock, guarded by
    # the account session and a per-patient recency check.
    with fetch_lock(wait_seconds=lock_wait(deadline), deadline=deadline):
        ensure_same_credentials()
        require_time_left(deadline)
        current_auth = read_auth(auth_file, digest, session_id)
        accepted = True
        existing = _read_cache_snapshot(cache_file)
        if existing is not None and _valid_cached_snapshot(existing, now):
            existing_session = existing.get("_sessionId")
            if existing_session in (None, session_id):
                existing_current = existing.get("current")
                existing_patient = existing.get("patient")
                existing_ts = int(existing_current.get("timestamp"))
                existing_pid = existing_patient.get("patientId")
                existing_seq = existing.get("_fetchSeq")
                if not isinstance(existing_seq, int) or isinstance(existing_seq, bool):
                    existing_seq = -1
                incoming_pid = snapshot["patient"]["patientId"]
                incoming_ts = snapshot["current"]["timestamp"]
                if existing_pid == incoming_pid and existing_ts > 0:
                    if incoming_ts < existing_ts:
                        accepted = False
                    elif incoming_ts == existing_ts and existing_seq > fetch_seq:
                        accepted = False
                elif existing_pid != incoming_pid and existing_seq > fetch_seq:
                    accepted = False
        if accepted:
            auth_matches = (
                auth is not None
                and current_auth is not None
                and current_auth["token"] == auth["token"]
                and current_auth["host"] == auth["host"]
                and current_auth.get("obtainedAt", 0) == auth.get("obtainedAt", 0)
            )
            if auth_matches:
                require_time_left(deadline)
                save_cookies(jar, cookies_file)
            require_time_left(deadline)
            atomic_write(cache_file, serialized)
            return snapshot
        return existing

# ---- CLI -------------------------------------------------------------------


def lock_path() -> Path:
    return state_dir() / "librelink-up.lock"


def login_lock_path() -> Path:
    return state_dir() / "librelink-up-login.lock"


@contextlib.contextmanager
def _file_lock(path: Path, wait_seconds=None, deadline=None):
    if wait_seconds is None:
        wait_seconds = LOCK_TIMEOUT_SECONDS
    now = time.monotonic()
    end = now + max(0.0, wait_seconds)
    if deadline is not None:
        end = min(end, deadline)
    fd = None
    acquired = False
    try:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
            os.fchmod(fd, 0o600)
        except OSError as error:
            raise ApiError("unexpected") from error
        while True:
            current = time.monotonic()
            if deadline is not None and current >= deadline:
                raise ApiError("busy")
            if current > end:
                raise ApiError("busy")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                remaining = end - time.monotonic()
                if remaining <= 0:
                    raise ApiError("busy")
                time.sleep(min(LOCK_POLL_SECONDS, remaining))
            except OSError as error:
                raise ApiError("unexpected") from error
        if deadline is not None and time.monotonic() >= deadline:
            raise ApiError("busy")
    except BaseException:
        if fd is not None:
            try:
                if acquired:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass
        raise
    try:
        yield
    finally:
        if fd is not None:
            try:
                if acquired:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass


@contextlib.contextmanager
def fetch_lock(wait_seconds=None, deadline=None):
    """Serialize account state writes, but never wait unbounded."""
    with _file_lock(lock_path(), wait_seconds=wait_seconds, deadline=deadline):
        yield


@contextlib.contextmanager
def login_lock(deadline=None):
    """Serialize login network requests separately from the account lock."""
    with _file_lock(
        login_lock_path(),
        wait_seconds=TIMEOUT_SECONDS * 2 + LOCK_TIMEOUT_SECONDS,
        deadline=deadline,
    ):
        yield


_FINGERPRINT_UNSET = object()


def write_error_cache(
    code: str, expected_fingerprint=_FINGERPRINT_UNSET, deadline=None
) -> None:
    """Publish an error to other bar instances only when no good cache exists."""
    if deadline is not None and time.monotonic() >= deadline:
        return
    path = cache_path()
    try:
        wait_seconds = lock_wait(deadline, 0.5)
        with fetch_lock(wait_seconds=wait_seconds, deadline=deadline):
            if deadline is not None and time.monotonic() >= deadline:
                return
            if (
                expected_fingerprint is not _FINGERPRINT_UNSET
                and current_config_fingerprint() != expected_fingerprint
            ):
                return
            existing = _read_cache_snapshot(path)
            if existing is not None and existing.get("ok") is True:
                return
            if deadline is not None and time.monotonic() >= deadline:
                return
            atomic_write(
                path,
                json.dumps({"ok": False, "errorCode": code}, separators=(",", ":")),
            )
    except (ApiError, OSError):
        pass


def cmd_fetch(version_override=None) -> int:
    deadline = time.monotonic() + FETCH_DEADLINE_SECONDS
    start_fingerprint = current_config_fingerprint()
    try:
        emit(public_snapshot(build_snapshot(version_override, deadline=deadline)))
    except ApiError as error:
        write_error_cache(error.code, start_fingerprint, deadline)
        emit({"ok": False, "errorCode": error.code})
    except Exception:
        write_error_cache("unexpected", start_fingerprint, deadline)
        emit({"ok": False, "errorCode": "unexpected"})
    return 0


MAX_STDIN_BYTES = 8192


_TEMP_SUFFIX_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_")


def _is_plugin_temp_name(name: str, file_name: str) -> bool:
    prefix = "." + file_name + "."
    if not name.startswith(prefix):
        return False
    suffix = name[len(prefix):]
    if suffix.startswith("tmp"):
        return True
    # Legacy tempfile.mkstemp(names) suffix was exactly 8 random chars.
    return len(suffix) == 8 and all(char in _TEMP_SUFFIX_CHARS for char in suffix)


def _cleanup_temp_entries(
    directory: Path, file_names: tuple[str, ...], errors: list[OSError]
) -> None:
    try:
        entries = list(directory.iterdir())
    except FileNotFoundError:
        return
    except OSError as error:
        errors.append(error)
        return
    for entry in entries:
        if not any(_is_plugin_temp_name(entry.name, name) for name in file_names):
            continue
        try:
            mode = entry.lstat().st_mode
            if not stat.S_ISREG(mode):
                continue
            entry.unlink()
        except FileNotFoundError:
            pass
        except OSError as error:
            errors.append(error)


def _account_state_paths() -> tuple[Path, ...]:
    return (auth_path(), cookie_path(), cache_path(), alert_path(), meta_path())


def _backup_account_state() -> dict[Path, str]:
    backup: dict[Path, str] = {}
    for path in _account_state_paths():
        try:
            backup[path] = read_bounded_text(path, 256 * 1024)
        except (OSError, ValueError, UnicodeDecodeError):
            continue
    return backup


def _restore_account_state(backup: dict[Path, str]) -> None:
    for path, text in backup.items():
        try:
            atomic_write(path, text)
        except OSError:
            pass


def clear_account_state() -> None:
    """Remove account-bound files and only our own atomic-write temp files."""
    paths = _account_state_paths()
    errors: list[OSError] = []
    for path in paths:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError as error:
            errors.append(error)
    _cleanup_temp_entries(
        state_dir(),
        tuple(path.name for path in paths),
        errors,
    )
    credentials = credentials_path()
    _cleanup_temp_entries(
        credentials.parent,
        (credentials.name,),
        errors,
    )
    if errors:
        raise OSError("account state cleanup failed")


def save_credentials_from_payload(payload) -> dict:
    """Validate credentials from stdin and write them without argv exposure."""
    if not isinstance(payload, dict):
        raise ApiError("invalid_input")
    email = payload.get("email")
    password = payload.get("password")
    if not isinstance(email, str):
        raise ApiError("invalid_email")
    email = email.strip()
    if (
        not email
        or len(email) > 254
        or email.count("@") != 1
        or CONTROL_RE.search(email)
        or SPACE_RE.search(email)
    ):
        raise ApiError("invalid_email")
    if not isinstance(password, str) or not password or len(password) > 512:
        raise ApiError("invalid_password")

    existing = {}
    try:
        raw = read_bounded_text(credentials_path(), MAX_CONFIG_BYTES)
        loaded = json.loads(raw)
        if isinstance(loaded, dict):
            existing = loaded
    except (OSError, ValueError, TypeError):
        existing = {}

    region_value = payload.get("region")
    if not isinstance(region_value, str) or not region_value.strip():
        region_value = (
            existing.get("region") if isinstance(existing.get("region"), str) else "EU"
        )
    region_text = region_value.strip()
    if region_text.upper() in REGION_HOSTS:
        region = region_text.upper()
    elif region_text.lower() in ALLOWED_HOSTS:
        region = region_text.lower()
    else:
        raise ApiError("invalid_region")

    patient_value = payload.get("patientId")
    if patient_value is None:
        patient_value = ""
    if not isinstance(patient_value, str):
        raise ApiError("invalid_patient_id")
    patient_id = patient_value.strip()
    if patient_id and not PATIENT_ID_RE.match(patient_id):
        raise ApiError("invalid_patient_id")

    version = normalize_version(
        payload.get("version"), normalize_version(existing.get("version"), API_VERSION)
    )

    config = {
        "email": email,
        "password": password,
        "region": region,
        "version": version,
        "sessionId": new_session_id(),
    }
    if patient_id:
        config["patientId"] = patient_id
    # Clear old account data before publishing new credentials, under the
    # caller's account lock. If either step fails, restore the old account
    # files so a failed save does not silently destroy the previous account.
    backup = _backup_account_state()
    try:
        clear_account_state()
        atomic_write(
            credentials_path(),
            json.dumps(config, indent=2, ensure_ascii=False) + "\n",
        )
    except BaseException:
        _restore_account_state(backup)
        raise
    return {"ok": True}


def cmd_save_credentials() -> int:
    try:
        # Read a single line instead of until EOF: the panel keeps stdin open
        # after writing the JSON payload and its trailing newline.
        raw = sys.stdin.readline(MAX_STDIN_BYTES + 1)
        if len(raw.rstrip("\r\n")) > MAX_STDIN_BYTES:
            raise ApiError("invalid_input")
        payload = json.loads(raw)
        with fetch_lock():
            emit(save_credentials_from_payload(payload))
    except ApiError as error:
        emit({"ok": False, "errorCode": error.code})
    except (ValueError, TypeError):
        emit({"ok": False, "errorCode": "invalid_input"})
    except OSError:
        emit({"ok": False, "errorCode": "save_failed"})
    except Exception:
        emit({"ok": False, "errorCode": "unexpected"})
    return 0


def cmd_account_info() -> int:
    """Return non-secret saved fields so the panel can prefill its login form."""
    try:
        raw = read_bounded_text(credentials_path(), MAX_CONFIG_BYTES)
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("config is not an object")
        email = data.get("email")
        email = email.strip()[:254] if isinstance(email, str) else ""
        region_value = data.get("region")
        region = "EU"
        if isinstance(region_value, str):
            if region_value.strip().upper() in REGION_HOSTS:
                region = region_value.strip().upper()
            elif region_value.strip().lower() in HOST_REGIONS:
                region = HOST_REGIONS[region_value.strip().lower()]
        patient_id = data.get("patientId")
        patient_id = (
            patient_id
            if isinstance(patient_id, str) and PATIENT_ID_RE.match(patient_id)
            else ""
        )
        emit(
            {
                "ok": True,
                "email": email,
                "region": region,
                "patientId": patient_id,
            }
        )
    except Exception:
        emit({"ok": False})
    return 0


def cmd_logout() -> int:
    """Forget the saved account and every cached piece of account data."""
    try:
        with fetch_lock():
            errors: list[OSError] = []
            try:
                credentials_path().unlink()
            except FileNotFoundError:
                pass
            except OSError as error:
                errors.append(error)
            try:
                clear_account_state()
            except OSError as error:
                errors.append(error)
            if errors:
                raise ApiError("unexpected")
        emit({"ok": True})
    except ApiError as error:
        emit({"ok": False, "errorCode": error.code})
    except Exception:
        emit({"ok": False, "errorCode": "unexpected"})
    return 0


def cmd_configure(args) -> int:
    path = credentials_path()
    existing = {}
    try:
        loaded = json.loads(read_bounded_text(path, MAX_CONFIG_BYTES))
        if isinstance(loaded, dict):
            existing = loaded
    except (OSError, ValueError, UnicodeDecodeError, TypeError):
        existing = {}

    try:
        default_email = (
            existing.get("email") if isinstance(existing.get("email"), str) else ""
        )
        email = (
            args.email
            if args.email is not None
            else input(
                "LibreLink Up email"
                + (f" [{default_email}]" if default_email else "")
                + ": "
            ).strip()
        )
        email = email.strip()
        if not email and default_email:
            email = default_email
        if not email or len(email) > 254:
            print("An email address is required.", file=sys.stderr)
            return 1
        email_changed = email.lower() != default_email.strip().lower()

        import getpass

        password = getpass.getpass("LibreLink Up password: ")
        if not password:
            if (
                isinstance(existing.get("password"), str)
                and existing["password"]
                and not email_changed
            ):
                password = existing["password"]
            else:
                print("A password is required.", file=sys.stderr)
                return 1
        if len(password) > 512:
            print("Password is too long.", file=sys.stderr)
            return 1

        default_region = (
            existing.get("region") if isinstance(existing.get("region"), str) else "EU"
        )
        region = (
            args.region
            if args.region is not None
            else input(f"Region (EU, US, RU, ...) [{default_region}]: ").strip()
        )
        if not region:
            region = default_region
        if region.upper() not in REGION_HOSTS and region.lower() not in ALLOWED_HOSTS:
            print(
                "Unknown region. Use one of: " + ", ".join(sorted(REGION_HOSTS)),
                file=sys.stderr,
            )
            return 1

        # A stored patient ID belongs to the old account only. Explicit "" or
        # "-" clears it; an empty interactive answer keeps the default.
        default_patient = (
            existing.get("patientId")
            if isinstance(existing.get("patientId"), str) and not email_changed
            else ""
        )
        if args.patient_id is not None:
            patient_id = args.patient_id.strip()
        else:
            if default_patient:
                hint = f"Patient ID (Enter to keep [{default_patient}], '-' to clear): "
            else:
                hint = "Patient ID (optional, Enter for first connection): "
            patient_id = input(hint).strip()
            if patient_id == "-":
                patient_id = ""
            elif not patient_id:
                patient_id = default_patient
        if patient_id == "-":
            patient_id = ""
        if patient_id and not PATIENT_ID_RE.match(patient_id):
            print(
                "Patient ID may contain only letters, digits and hyphens (max 64 characters).",
                file=sys.stderr,
            )
            return 1
    except (EOFError, KeyboardInterrupt):
        print("\nCancelled.", file=sys.stderr)
        return 1

    version = (
        existing.get("version")
        if isinstance(existing.get("version"), str)
        and VERSION_RE.match(existing["version"])
        else API_VERSION
    )
    config = {
        "email": email,
        "password": password,
        "region": region.upper() if region.upper() in REGION_HOSTS else region.lower(),
        "version": version,
        "sessionId": new_session_id(),
    }
    if patient_id:
        config["patientId"] = patient_id
    try:
        with fetch_lock():
            backup = _backup_account_state()
            try:
                clear_account_state()
                atomic_write(
                    path, json.dumps(config, indent=2, ensure_ascii=False) + "\n"
                )
            except BaseException:
                _restore_account_state(backup)
                raise
    except ApiError:
        print("Another refresh is still running. Try again.", file=sys.stderr)
        return 1
    except OSError:
        print("Could not save credentials.", file=sys.stderr)
        return 1
    print(f"Saved LibreLink Up credentials to {path} (mode 0600).")
    print("Cached auth and readings were cleared; the next fetch logs in again.")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="LibreLink Up helper for the Omarchy bar plugin"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    fetch = commands.add_parser("fetch", help="refresh and print a JSON snapshot")
    fetch.add_argument("--version", default=None)
    commands.add_parser(
        "save-credentials",
        help="read credentials JSON from stdin and save them (mode 0600)",
    )
    commands.add_parser(
        "account-info", help="print non-secret saved account fields for the panel"
    )
    commands.add_parser(
        "logout", help="remove saved credentials and all cached account data"
    )
    configure = commands.add_parser("configure", help="save account credentials")
    configure.add_argument("--email")
    configure.add_argument("--region")
    configure.add_argument("--patient-id", dest="patient_id")
    args = parser.parse_args(argv)
    if args.command == "fetch":
        return cmd_fetch(args.version)
    if args.command == "configure":
        return cmd_configure(args)
    if args.command == "save-credentials":
        return cmd_save_credentials()
    if args.command == "account-info":
        return cmd_account_info()
    if args.command == "logout":
        return cmd_logout()
    return cmd_fetch()


if __name__ == "__main__":
    raise SystemExit(main())
