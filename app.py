#!/usr/bin/env python3
"""
Bulk Image & Video Downloader
Flask backend with SQLite history tracking.
"""

import collections
import csv
import hashlib
import hmac
import http.cookiejar
import ipaddress
import io
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import sys
import threading
import uuid
import time
import zipfile
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
import subprocess
from urllib.parse import urlparse, unquote, urljoin, quote

import requests
from flask import Flask, Response, g, request, jsonify, send_file, send_from_directory
from werkzeug.http import parse_options_header
from openpyxl import load_workbook

import crawler
import browser as realbrowser   # real Chromium for JavaScript pages / bot-protected sites

BASE_DIR = Path(__file__).parent.resolve()

# ---------------------------------------------------------------------------
# Deployment settings (all optional, set as environment variables)
#
#   BULK_GRAB_SERVER_MODE   1 = public server: EVERY visitor is a "remote" person. Nothing is stored on
#                           the server: a file is fetched from its source and handed to the person's
#                           browser at the same moment, so it lands in the Downloads folder of THEIR
#                           device. Switched on automatically on Railway.
#   BULK_GRAB_DATA_DIR      where the SQLite history database lives. On Railway this is the Volume
#                           mount path when you add a Volume (RAILWAY_VOLUME_MOUNT_PATH). Only the
#                           small database is kept there - never downloaded files.
#   BULK_GRAB_HISTORY_DAYS  history older than this many days is deleted from the database
#                           (default 90 on a server, 0 = keep for ever on your own computer)
#   BULK_GRAB_PASSWORD      ask everybody for this password (any user name) before using the site
#   BULK_GRAB_MAX_CONCURRENT  files being sent at the same time on the whole server (default 3)
#   BULK_GRAB_COOKIES       contents of a cookies.txt (Netscape format) for sites that need a login
# ---------------------------------------------------------------------------
SERVER_MODE = (os.environ.get("BULK_GRAB_SERVER_MODE", "").strip().lower() in ("1", "true", "yes", "on")
               or any(os.environ.get(k) for k in ("RAILWAY_ENVIRONMENT", "RAILWAY_PROJECT_ID",
                                                 "RAILWAY_SERVICE_ID")))
DATA_DIR = Path(os.environ.get("BULK_GRAB_DATA_DIR")
                or os.environ.get("RAILWAY_VOLUME_MOUNT_PATH")
                or BASE_DIR).resolve()
DB_PATH = DATA_DIR / "bulk_grab.sqlite"
DOWNLOAD_BASE = DATA_DIR / "downloads"

# ---------------------------------------------------------------------------
# Termination & Signal Handling (ensures CTRL+C always stops server immediately)
# ---------------------------------------------------------------------------

def _force_exit():
    """Immediately kill the process without hanging on thread joins or atexit."""
    print("\n[Server] Process terminated by user.", flush=True)
    os._exit(0)

if __name__ == "__main__":      # (not under gunicorn: it manages its own shutdown signals)
    if os.name == "nt":
        try:
            import ctypes
            import ctypes.wintypes
            _HANDLER_ROUTINE = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_ulong)
            def _console_ctrl_handler(ctrl_type):
                _force_exit()
                return True
            _nt_handler = _HANDLER_ROUTINE(_console_ctrl_handler)
            ctypes.windll.kernel32.SetConsoleCtrlHandler(_nt_handler, True)
        except Exception:
            pass

    try:
        signal.signal(signal.SIGINT, lambda s, f: _force_exit())
    except Exception:
        pass
    if hasattr(signal, "SIGTERM"):
        try:
            signal.signal(signal.SIGTERM, lambda s, f: _force_exit())
        except Exception:
            pass

# ---------------------------------------------------------------------------
# Batch Cancellation Tracking
# ---------------------------------------------------------------------------

ACTIVE_BATCH_CANCELS = {}
_cancel_lock = threading.Lock()

def is_batch_cancelled(batch_id: str) -> bool:
    with _cancel_lock:
        evt = ACTIVE_BATCH_CANCELS.get(batch_id)
        return evt.is_set() if evt else False

def set_batch_cancelled(batch_id: str):
    with _cancel_lock:
        evt = ACTIVE_BATCH_CANCELS.get(batch_id)
        if evt:
            evt.set()

# ---------------------------------------------------------------------------
# Server State Tracking (running vs stopped)
# ---------------------------------------------------------------------------

SERVER_STATUS = "running"
_status_lock = threading.Lock()

def is_server_running() -> bool:
    with _status_lock:
        return SERVER_STATUS == "running"

def set_server_status(status: str):
    global SERVER_STATUS
    with _status_lock:
        SERVER_STATUS = status

# static_folder=None: the project folder (database, cookies.txt, source code) must never be
# reachable from the web. Only the few files the page needs are served, by name (see below).
app = Flask(__name__, static_folder=None)

_PUBLIC_FILES = {"favicon.ico", "favicon.svg", "apple-touch-icon.png", "styles.css", "bulk_grab.js"}


@app.route("/<path:filename>")
def public_file(filename):
    if filename not in _PUBLIC_FILES:
        return jsonify({"error": "Not found"}), 404
    return send_from_directory(str(BASE_DIR), filename)

# ---------------------------------------------------------------------------
# Multi-user support
#
# Every browser gets a private random ID (a cookie). Its history and settings are kept
# apart from everybody else's. Nothing is stored on the server for visitors: their files are
# streamed from the source straight into their own browser (see "Saving straight to the
# person's device" below), and only the history lives in SQLite. Only a request made on the
# server machine itself (127.0.0.1) may pick a custom folder, stop the server, or change the
# server-wide "downloads at a time" limit.
# ---------------------------------------------------------------------------

UID_COOKIE = "bg_uid"
USERS_DIR = DOWNLOAD_BASE / "users"        # only used to clean up copies kept by older versions
_LOOPBACK = {"127.0.0.1", "::1", "::ffff:127.0.0.1"}
try:
    HISTORY_DAYS = float(os.environ.get("BULK_GRAB_HISTORY_DAYS", "90" if SERVER_MODE else "0"))
except ValueError:
    HISTORY_DAYS = 90.0 if SERVER_MODE else 0.0
_MB = 1024 * 1024
MAINTENANCE_EVERY_SECONDS = 600                # how often the background upkeep runs
SERVER_WIDE_SETTINGS = {"max_concurrent", "browser_visible", "proxy"}      # one value for everybody
HOST_ONLY_SETTINGS = {"folder_path", "browser_visible", "proxy"}           # only meaningful on the server machine


def is_host_request() -> bool:
    """True only for a person using the browser on the computer that runs the server."""
    if SERVER_MODE:
        return False                           # a public server has no "host" person
    if request.headers.get("X-Forwarded-For"):
        return False                           # came through a reverse proxy: not local
    return (request.remote_addr or "") in _LOOPBACK


ACCESS_PASSWORD = os.environ.get("BULK_GRAB_PASSWORD", "")


@app.route("/healthz")
def healthz():
    return "ok", 200, {"Cache-Control": "no-store"}


@app.before_request
def _require_password():
    """Optional shared password (BULK_GRAB_PASSWORD) so strangers cannot use your server."""
    if not ACCESS_PASSWORD or request.path == "/healthz":
        return None
    auth = request.authorization
    if auth and hmac.compare_digest((auth.password or "").encode(), ACCESS_PASSWORD.encode()):
        return None
    return Response("Password required", 401, {"WWW-Authenticate": 'Basic realm="Bulk downloader"'})


@app.before_request
def _identify_user():
    uid = request.cookies.get(UID_COOKIE, "")
    g.new_uid = not re.fullmatch(r"[0-9a-f]{32}", uid)
    g.uid = uuid.uuid4().hex if g.new_uid else uid


@app.after_request
def _remember_user(resp):
    if getattr(g, "new_uid", False):
        resp.set_cookie(UID_COOKIE, g.uid, max_age=365 * 24 * 3600, httponly=True, samesite="Lax")
    return resp


def _owner_clause(prefix: str = ""):
    """SQL + params selecting the batches the current person may see."""
    if is_host_request():          # the server machine also sees history from before multi-user mode
        return f"({prefix}owner=? OR {prefix}owner IS NULL)", (g.uid,)
    return f"{prefix}owner=?", (g.uid,)


def _own_batch(conn, batch_id: str):
    clause, params = _owner_clause()
    return conn.execute(f"SELECT * FROM download_batches WHERE id=? AND {clause}",
                        (batch_id,) + params).fetchone()


def _scrub_settings(st: dict) -> dict:
    """Settings as shown to a person on another device: no server folder, proxy or window control."""
    if not is_host_request():
        st["folder_path"] = ""
        st["proxy"] = ""
        st["browser_visible"] = False
    return st


def _public_batch(b: dict) -> dict:
    """Hide server folder paths from people who are not on the server machine."""
    if not is_host_request():
        b = dict(b)
        b["folder_path"] = DEVICE_LABEL
        b.pop("owner", None)
    return b


def _parse_ts(value):
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


def purge_legacy_server_copies() -> int:
    """
    Earlier versions kept a private copy of every file on the server (downloads/users/<visitor>/<batch>).
    Nothing is stored there any more, so remove what an old version left behind: it frees the
    storage, and the history rows are marked as 'files removed'. Only folders that look exactly
    like the old per-visitor folders (32 hex characters) are touched. Returns folders removed.
    """
    removed = 0
    try:
        if not USERS_DIR.is_dir():
            return 0
        for user_dir in USERS_DIR.iterdir():
            if user_dir.is_dir() and re.fullmatch(r"[0-9a-f]{32}", user_dir.name):
                shutil.rmtree(user_dir, ignore_errors=True)
                removed += 1
        try:
            USERS_DIR.rmdir()                  # only succeeds when it is empty
        except OSError:
            pass
        conn = get_db()
        try:
            conn.execute("UPDATE download_batches SET files_deleted=1 WHERE folder_path LIKE ?",
                         (str(USERS_DIR) + "%",))
            conn.commit()
        finally:
            conn.close()
    except OSError:
        pass
    return removed


def prune_history() -> int:
    """Delete finished history older than HISTORY_DAYS from SQLite. Returns batches removed."""
    if HISTORY_DAYS <= 0:
        return 0
    cutoff = (datetime.utcnow() - timedelta(days=HISTORY_DAYS)).isoformat()
    with _runner_lock:
        running = set(BATCH_RUNNERS.keys())
    with _cancel_lock:
        running |= set(ACTIVE_BATCH_CANCELS.keys())
    conn = get_db()
    try:
        ids = [r[0] for r in conn.execute(
            "SELECT id FROM download_batches WHERE created_at < ? AND status NOT IN ('downloading','pending')",
            (cutoff,))]
        ids = [i for i in ids if i not in running]
        for i in range(0, len(ids), 200):
            part = ids[i:i + 200]
            marks = ",".join("?" * len(part))
            conn.execute(f"DELETE FROM download_items WHERE batch_id IN ({marks})", part)
            conn.execute(f"DELETE FROM download_batches WHERE id IN ({marks})", part)
        conn.commit()
        if ids:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")      # give the space back to the disk
        return len(ids)
    finally:
        conn.close()


def _maintenance_loop():
    """Background upkeep: close batches nobody is looking at, trim old history."""
    last_prune = 0.0
    while True:
        try:
            n = reap_abandoned_batches()
            if n:
                print(f"  [upkeep] closed {n} batch(es) that nobody was watching any more")
            if time.time() - last_prune > 6 * 3600:
                last_prune = time.time()
                n = prune_history()
                if n:
                    print(f"  [upkeep] removed {n} old batch(es) from the history")
        except Exception as e:                   # never let the scheduler die
            print(f"  [upkeep] error: {e}")
        time.sleep(MAINTENANCE_EVERY_SECONDS)


app.config["MAX_CONTENT_LENGTH"] = 100 * 1024 * 1024  # 100MB max upload

# ---------------------------------------------------------------------------
# Video platform detection
# ---------------------------------------------------------------------------

VIDEO_PLATFORMS = [
    "youtube.com", "youtu.be", "vimeo.com", "dailymotion.com", "tiktok.com",
    "twitter.com", "x.com", "instagram.com", "facebook.com", "reddit.com",
    "twitch.tv", "bilibili.com", "soundcloud.com", "spotify.com",
]


def is_video_platform(url: str) -> bool:
    """Check if URL belongs to a known video platform (exact domain or subdomain)."""
    hostname = (urlparse(url).hostname or "").lower()
    return any(hostname == d or hostname.endswith("." + d) for d in VIDEO_PLATFORMS)


def detect_url_type(url: str) -> str:
    """Detect whether a URL is an image, video platform, or unknown."""
    parsed = urlparse(url)
    path = unquote(parsed.path).lower()
    ext = Path(path).suffix

    if ext in IMAGE_EXTENSIONS:
        return "image"
    if ext in VIDEO_EXTENSIONS:
        return "video"
    if is_video_platform(url):
        return "video"
    return "unknown"


# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------

def get_db():
    # timeout: many download threads write status rows at the same time
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db():
    conn = get_db()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS download_batches (
            id TEXT PRIMARY KEY,
            created_at TEXT NOT NULL,
            folder_path TEXT NOT NULL,
            total_links INTEGER DEFAULT 0,
            total_images INTEGER DEFAULT 0,
            total_videos INTEGER DEFAULT 0,
            total_pages INTEGER DEFAULT 0,
            total_documents INTEGER DEFAULT 0,
            total_other INTEGER DEFAULT 0,
            total_success INTEGER DEFAULT 0,
            total_failed INTEGER DEFAULT 0,
            status TEXT DEFAULT 'pending'
        );

        CREATE TABLE IF NOT EXISTS download_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id TEXT NOT NULL,
            url TEXT NOT NULL,
            file_type TEXT,
            file_name TEXT,
            file_size INTEGER DEFAULT 0,
            status TEXT DEFAULT 'pending',
            error_message TEXT,
            downloaded_at TEXT,
            FOREIGN KEY (batch_id) REFERENCES download_batches(id)
        );

        CREATE INDEX IF NOT EXISTS idx_items_batch ON download_items(batch_id);
        CREATE INDEX IF NOT EXISTS idx_batches_created ON download_batches(created_at);

        -- Options the user picked in the page (link type, file types, quality, folder...)
        CREATE TABLE IF NOT EXISTS app_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
    """)
    # Upgrade databases created by older versions (keeps existing history)
    _ensure_column(conn, "download_items", "page_url", "TEXT")
    _ensure_column(conn, "download_items", "bytes_done", "INTEGER DEFAULT 0")
    _ensure_column(conn, "download_items", "bytes_total", "INTEGER DEFAULT 0")
    _ensure_column(conn, "download_items", "speed_bps", "INTEGER DEFAULT 0")   # live download speed, bytes/second
    _ensure_column(conn, "download_items", "attempts", "INTEGER DEFAULT 0")
    _ensure_column(conn, "download_items", "resume_info", "TEXT")   # JSON: how to continue a failed file
    _ensure_column(conn, "download_batches", "total_other", "INTEGER DEFAULT 0")
    _ensure_column(conn, "download_batches", "total_pages", "INTEGER DEFAULT 0")
    _ensure_column(conn, "download_batches", "total_documents", "INTEGER DEFAULT 0")
    _ensure_column(conn, "download_batches", "owner", "TEXT")     # which browser started the batch
    _ensure_column(conn, "download_batches", "files_deleted", "INTEGER DEFAULT 0")   # (old versions) server copy removed
    _ensure_column(conn, "download_items", "route", "TEXT")        # direct | video | page | playlist | asset
    _ensure_column(conn, "download_items", "parent_id", "INTEGER")  # page / playlist row this file was found in
    _ensure_column(conn, "download_items", "meta", "TEXT")          # JSON: quality, asset kind, referer ...
    conn.execute("CREATE INDEX IF NOT EXISTS idx_items_parent ON download_items(parent_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_batches_owner ON download_batches(owner)")
    conn.commit()
    conn.close()


def _ensure_column(conn, table: str, column: str, ddl: str):
    cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


# ---------------------------------------------------------------------------
# Saved settings (stored in SQLite so they survive page reloads and restarts)
# ---------------------------------------------------------------------------

# Defaults used until the user changes something. An empty folder_path means
# "use the app's default downloads folder".
MAX_CONCURRENT_LIMIT = 10     # highest value allowed for "downloads at a time"

SETTING_DEFAULTS = {
    "link_mode": "auto",
    "asset_types": list(crawler.ASSET_TYPES),
    "same_site": False,
    "embedded_videos": False,
    "used_only": True,       # only images actually used on the page (skip unused CSS images)
    "js_render": "auto",     # off | auto | always: open pages in a real browser so JavaScript content loads
    "browser_visible": False,  # server computer only: show the browser window (to pass a human check)
    "proxy": "",             # server computer only: proxy for every request, e.g. http://user:pass@host:8080
    "video_quality": "best",
    "folder_path": "",
    "auto_resume": True,     # wait for the connection and carry on from where a file stopped
    "max_concurrent": 1,     # how many files download at the same time (1 = one after another)
}


def _validate_setting(key: str, value):
    """Return a clean value for one setting, or raise ValueError."""
    if key == "link_mode":
        if value in ("auto", "pages", "direct"):
            return value
    elif key == "asset_types":
        if isinstance(value, list) and all(isinstance(v, str) for v in value):
            # keep the canonical order; an empty list is allowed (user unticked everything)
            return [t for t in crawler.ASSET_TYPES if t in value]
    elif key in ("same_site", "embedded_videos", "used_only", "auto_resume", "browser_visible"):
        if isinstance(value, bool):
            return value
    elif key == "js_render":
        if value in ("off", "auto", "always"):
            return value
    elif key == "proxy":
        if isinstance(value, str) and len(value) <= 500:
            value = value.strip()
            if not value or re.fullmatch(r"(?:https?|socks4|socks5h?)://[^\s]+", value):
                return value
    elif key == "max_concurrent":
        if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= MAX_CONCURRENT_LIMIT:
            return value
    elif key == "video_quality":
        if value in VIDEO_QUALITIES:
            return value
    elif key == "folder_path":
        if isinstance(value, str) and len(value) <= 1000:
            return value.strip()
    raise ValueError(f"Invalid value for '{key}'")


def get_settings(uid: str = None) -> dict:
    """
    Saved settings, with defaults filled in for anything not saved yet.
    With a uid the person's own values are used; the server-wide ones
    (downloads at a time) always come from the shared value.
    """
    settings = dict(SETTING_DEFAULTS)
    conn = get_db()
    try:
        stored = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM app_settings")}
    finally:
        conn.close()
    for key in SETTING_DEFAULTS:
        if uid and key not in SERVER_WIDE_SETTINGS:
            raw = stored.get(f"u:{uid}:{key}", stored.get(key))   # first visit: start from the shared value
        else:
            raw = stored.get(key)
        if raw is None:
            continue
        try:
            settings[key] = _validate_setting(key, json.loads(raw))
        except ValueError:
            pass  # corrupted value (bad JSON or invalid): keep the default
    return settings


def save_settings(updates: dict, uid: str = None, is_host: bool = True) -> dict:
    """Validate and save the given settings (others are left as they are)."""
    clean = {}
    for key, value in updates.items():
        if key not in SETTING_DEFAULTS:
            continue
        if not is_host and (key in SERVER_WIDE_SETTINGS or key in HOST_ONLY_SETTINGS):
            continue          # people on other devices cannot change these
        clean[key] = _validate_setting(key, value)
    conn = get_db()
    try:
        for key, value in clean.items():
            db_key = key if (not uid or key in SERVER_WIDE_SETTINGS) else f"u:{uid}:{key}"
            conn.execute(
                "INSERT INTO app_settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (db_key, json.dumps(value)),
            )
        conn.commit()
    finally:
        conn.close()
    return get_settings(uid)


# ---------------------------------------------------------------------------
# Download engine
# ---------------------------------------------------------------------------

IMAGE_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp",
    ".svg", ".ico", ".tiff", ".tif", ".avif", ".heic", ".heif",
}

VIDEO_EXTENSIONS = {
    ".mp4", ".webm", ".mkv", ".avi", ".mov", ".wmv",
    ".flv", ".m4v", ".mpg", ".mpeg", ".3gp",
}

CHUNK_SIZE = 256 * 1024   # was 8192: tiny reads = many more Python/syscall round-trips per second
REQUEST_TIMEOUT = 60

# One shared Session: re-uses TCP/TLS connections (keep-alive) instead of doing a fresh
# handshake for every single file, which matters a lot when a page has hundreds of assets.
from requests.adapters import HTTPAdapter
HTTP = requests.Session()
_adapter = HTTPAdapter(pool_connections=32, pool_maxsize=32, max_retries=0)
HTTP.mount("http://", _adapter)
HTTP.mount("https://", _adapter)


def apply_network_settings() -> None:
    """Push the server-wide proxy / browser-window settings to the HTTP session and the browser."""
    try:
        st = get_settings()
    except Exception:
        return
    proxy = st.get("proxy") or ""
    HTTP.proxies = {"http": proxy, "https": proxy} if proxy else {}
    realbrowser.configure(st.get("browser_visible", False), proxy)


# A site that refuses a plain request but may well serve a real browser.
class SiteBlocked(Exception):
    def __init__(self, status: int):
        super().__init__(f"HTTP {status}: blocked by the site")
        self.status = status


def _is_blocked(resp) -> bool:
    """403, or a 429/503 sent by Cloudflare's bot filter (a plain 503 is an ordinary server error)."""
    if resp.status_code == 403:
        return True
    if resp.status_code in (429, 503):
        h = resp.headers
        return bool(h.get("cf-mitigated") or h.get("cf-ray") or h.get("server", "").lower().startswith("cloudflare"))
    return False


def _browser_fetch(url: str, referer: str = None, max_bytes: int = None):
    """Get a file through the real browser. (bytes, content_type) or None."""
    if not realbrowser.is_available():
        return None
    apply_network_settings()
    return realbrowser.fetch(url, referer, max_bytes or realbrowser.FETCH_MAX_BYTES)


def classify_url(url: str) -> str:
    """Best-effort classification based on URL path."""
    parsed = urlparse(url)
    path = unquote(parsed.path).lower()
    ext = Path(path).suffix
    if ext in IMAGE_EXTENSIONS:
        return "image"
    if ext in VIDEO_EXTENSIONS:
        return "video"
    return "unknown"


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/125.0.0.0 Safari/537.36"
)
HTML_ACCEPT = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"

MAX_HTML_BYTES = 25 * 1024 * 1024    # largest page we will scan
MAX_CSS_BYTES = 5 * 1024 * 1024      # largest stylesheet we will scan
MAX_CSS_FILES = 40                   # stylesheets scanned per page (incl. @import)
MAX_ASSETS_PER_PAGE = 3000           # safety cap per page
# ---------------------------------------------------------------------------
# Download queue: "downloads at a time"
# ---------------------------------------------------------------------------
# The number of simultaneous downloads is a saved setting ("max_concurrent", default 1).
# Two first-in-first-out gates enforce it, so links are always served in the order they
# were added - also links that are added while a download is already running:
#   LINK_GATE - how many links (pages / direct files / videos) are worked on at once
#   FILE_GATE - how many files are actually transferred at once
# Both use the same limit. Changing the setting takes effect immediately; downloads that
# are already running are never interrupted, the limit applies to what starts next.

class _Ticket:
    __slots__ = ()


class Gate:
    """At most `limit` holders at once. Waiters are served strictly in ticket order."""

    def __init__(self, limit: int = 1):
        self._cond = threading.Condition()
        self._limit = max(1, int(limit))
        self._active = 0
        self._queue = collections.deque()

    @property
    def limit(self) -> int:
        return self._limit

    def set_limit(self, n: int):
        with self._cond:
            self._limit = max(1, int(n))
            self._cond.notify_all()

    def ticket(self):
        """Take a place in the line (do this in the order the work should run)."""
        t = _Ticket()
        with self._cond:
            self._queue.append(t)
        return t

    def discard(self, t):
        """Give a place back without using it (safe to call after wait())."""
        with self._cond:
            try:
                self._queue.remove(t)
            except ValueError:
                return
            self._cond.notify_all()

    def wait(self, t, abort=None, force=None) -> bool:
        """Block until it is this ticket's turn. True = a slot is held (call release()).
        False = abort() became true first; no slot is held.
        force() -> True means "start now": the ticket skips the line and the limit
        (the user clicked 'pending' on this file)."""
        with self._cond:
            while True:
                if force is not None and force():
                    try:
                        self._queue.remove(t)
                    except ValueError:
                        pass
                    self._active += 1
                    self._cond.notify_all()
                    return True
                if self._queue and self._queue[0] is t and self._active < self._limit:
                    self._queue.popleft()
                    self._active += 1
                    self._cond.notify_all()
                    return True
                if abort is not None and abort():
                    try:
                        self._queue.remove(t)
                    except ValueError:
                        pass
                    self._cond.notify_all()
                    return False
                self._cond.wait(0.25)

    def release(self):
        with self._cond:
            self._active = max(0, self._active - 1)
            self._cond.notify_all()


LINK_GATE = Gate(1)
FILE_GATE = Gate(1)
WORKER_THREADS = MAX_CONCURRENT_LIMIT    # threads per pool; the gates decide how many really run
_TL = threading.local()                  # carries a pre-made FILE_GATE ticket to download_file/video


def apply_concurrency(n: int = None) -> int:
    """Set the 'downloads at a time' limit (from the saved setting when n is None)."""
    if n is None:
        env_n = os.environ.get("BULK_GRAB_MAX_CONCURRENT", "").strip()
        if env_n.isdigit():
            n = int(env_n)
        elif SERVER_MODE:
            n = 3                      # files sent at the same time (nothing is stored: only bandwidth / CPU)
        else:
            try:
                n = get_settings().get("max_concurrent", 1)
            except Exception:
                n = 1
    n = max(1, min(MAX_CONCURRENT_LIMIT, int(n)))
    LINK_GATE.set_limit(n)
    FILE_GATE.set_limit(n)
    return n


# Folder (inside each page folder) used for every kind of asset
ASSET_SUBDIRS = {
    "image": "images", "video": "videos", "embed": "videos", "stream": "videos",
    "css": "css", "js": "js", "font": "fonts", "document": "documents",
}
# file_type stored in the DB for each kind
KIND_FILE_TYPE = {
    "image": "image", "video": "video", "embed": "video", "stream": "video",
    "css": "css", "js": "js", "font": "font", "document": "document",
}

CONTENT_TYPE_EXT = {
    "image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif",
    "image/webp": ".webp", "image/svg+xml": ".svg", "image/bmp": ".bmp",
    "image/tiff": ".tiff", "image/avif": ".avif", "image/heic": ".heic",
    "image/x-icon": ".ico", "image/vnd.microsoft.icon": ".ico",
    "video/mp4": ".mp4", "video/webm": ".webm", "video/x-matroska": ".mkv",
    "video/avi": ".avi", "video/quicktime": ".mov", "video/x-ms-wmv": ".wmv",
    "video/x-flv": ".flv", "video/mpeg": ".mpg", "video/3gpp": ".3gp",
    "video/ogg": ".ogv",
    "audio/mpeg": ".mp3", "audio/mp4": ".m4a", "audio/ogg": ".ogg",
    "audio/wav": ".wav", "audio/webm": ".weba",
    "text/css": ".css", "text/html": ".html", "application/xhtml+xml": ".html",
    "text/javascript": ".js", "application/javascript": ".js",
    "application/x-javascript": ".js",
    "font/woff": ".woff", "font/woff2": ".woff2", "font/ttf": ".ttf",
    "font/otf": ".otf", "application/font-woff": ".woff",
    "application/font-woff2": ".woff2",
    "application/vnd.ms-fontobject": ".eot",
    "application/pdf": ".pdf", "application/zip": ".zip",
}


def _headers(referer: str = None, accept: str = "*/*") -> dict:
    h = {
        "User-Agent": USER_AGENT,
        "Accept": accept,
        "Accept-Language": "en-US,en;q=0.9",
    }
    if referer:
        h["Referer"] = referer  # some CDNs block hotlinking without a referer
    return h


# ---------------------------------------------------------------------------
# Public server: do not let visitors reach the server's own / private network
# ---------------------------------------------------------------------------

def check_public_url(url: str, force: bool = False) -> None:
    """Server mode (or force=True, used for every visitor who is not on the server machine):
    refuse links that point at this machine or a private network
    (e.g. http://localhost:5500, http://169.254.169.254, http://10.0.0.5). Raises ValueError."""
    if not SERVER_MODE and not force:
        return
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ValueError("Only http(s) links are allowed")
    host = p.hostname
    try:
        infos = socket.getaddrinfo(host, p.port or (443 if p.scheme == "https" else 80),
                                   type=socket.SOCK_STREAM)
    except socket.gaierror:
        return                                  # unknown host: the download itself will fail
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified):
            raise ValueError("Links to private or internal addresses are not allowed on this server")


# ---------------------------------------------------------------------------
# Sites that need a login cookie before they hand out the file
# ---------------------------------------------------------------------------

# Optional: put a cookies.txt (Netscape format, exported from your browser with an extension
# such as "Get cookies.txt LOCALLY") next to app.py and it is used for every download
# (direct links and yt-dlp), so links that need your login work like in your browser.
COOKIES_FILE = BASE_DIR / "cookies.txt"


def load_cookies_file() -> None:
    env_cookies = os.environ.get("BULK_GRAB_COOKIES", "")
    if env_cookies.strip():                    # handy on Railway, where you cannot upload a file
        try:
            COOKIES_FILE.write_text(env_cookies.replace("\\n", "\n"), encoding="utf-8")
        except OSError as e:
            print(f"[cookies] could not write {COOKIES_FILE.name}: {e}", flush=True)
    if not COOKIES_FILE.is_file():
        return
    try:
        jar = http.cookiejar.MozillaCookieJar(str(COOKIES_FILE))
        jar.load(ignore_discard=True, ignore_expires=True)
        for c in jar:
            HTTP.cookies.set_cookie(c)
        print(f"[cookies] loaded {len(jar)} cookies from {COOKIES_FILE.name}", flush=True)
    except Exception as e:
        print(f"[cookies] could not read {COOKIES_FILE.name}: {e}", flush=True)


_gofile = {"token": None, "time": 0.0}
_gofile_lock = threading.Lock()


def _gofile_token(force: bool = False):
    """gofile.io only serves files to a browser that holds an 'accountToken' cookie.
    A guest account is created on demand (this is what the website does for you)."""
    with _gofile_lock:
        if _gofile["token"] and not force and time.time() - _gofile["time"] < 3000:
            return _gofile["token"]
        try:
            r = requests.post("https://api.gofile.io/accounts", timeout=20,
                              headers={"User-Agent": USER_AGENT},
                              proxies=HTTP.proxies or None)
            j = r.json()
            tok = (j.get("data") or {}).get("token") if j.get("status") == "ok" else None
        except Exception as e:
            print(f"[gofile] could not get a guest token: {e}", flush=True)
            tok = None
        if tok:
            _gofile["token"], _gofile["time"] = tok, time.time()
        return tok


def site_headers(url: str, refresh: bool = False) -> dict:
    """Extra request headers a site needs for this link (empty for most sites)."""
    host = (urlparse(url).hostname or "").lower()
    if host == "gofile.io" or host.endswith(".gofile.io"):
        tok = _gofile_token(force=refresh)
        if tok:
            return {"Cookie": f"accountToken={tok}", "Referer": "https://gofile.io/"}
    return {}


# File types that can never be a web page: if the server answers with HTML for one of
# these, it sent a login / error / "click to download" page instead of the file.
_BINARY_EXTS = None


def _is_web_page_for_file(url: str, content_type: str) -> bool:
    global _BINARY_EXTS
    if _BINARY_EXTS is None:
        _BINARY_EXTS = (VIDEO_EXTENSIONS | IMAGE_EXTENSIONS | {
            ".mp3", ".m4a", ".flac", ".wav", ".ogg", ".aac", ".opus",
            ".zip", ".rar", ".7z", ".tar", ".gz", ".iso", ".exe", ".msi", ".apk", ".dmg",
            ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".epub", ".torrent"})
    ct = (content_type or "").lower()
    if not (ct.startswith("text/html") or ct.startswith("application/xhtml")):
        return False
    return Path(unquote(urlparse(url).path)).suffix.lower() in _BINARY_EXTS


# ---------------------------------------------------------------------------
# Progress in the console window (like yt-dlp does for videos)
# ---------------------------------------------------------------------------

_console_lock = threading.Lock()
_console_state = {}       # item id -> {"t0": start, "last": last print, "printed": bool}
CONSOLE_INTERVAL = 2.0    # seconds between lines for one file


def _fmt_bytes(n) -> str:
    n = float(n or 0)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.2f}{unit}"
        n /= 1024


def _fmt_eta(seconds) -> str:
    seconds = int(max(0, seconds))
    h, rem = divmod(seconds, 3600)
    m, sec = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{sec:02d}" if h else f"{m:02d}:{sec:02d}"


def console_progress(item_id: int, name: str, done: int, total: int, speed: float = 0) -> None:
    """Print one progress line for a file that is not downloaded by yt-dlp.
    Quick files (small images ...) finish before the first line is due, so they print nothing."""
    now = time.time()
    with _console_lock:
        st = _console_state.setdefault(item_id, {"t0": now, "last": now, "printed": False})
        if now - st["last"] < CONSOLE_INTERVAL:
            return
        st["last"], st["printed"] = now, True
        if total and total >= done:
            pct = f"{done * 100 / total:5.1f}%"
            rate = f" at {_fmt_bytes(speed)}/s" if speed else ""
            eta = f" ETA {_fmt_eta((total - done) / speed)}" if speed else ""
            line = f"[download] {pct} of {_fmt_bytes(total)}{rate}{eta}"
        else:
            rate = f" at {_fmt_bytes(speed)}/s" if speed else ""
            line = f"[download] {_fmt_bytes(done)}{rate} (size unknown)"
        print(f"{line}  - {name}", flush=True)


def console_done(item_id: int, name: str, size: int) -> None:
    with _console_lock:
        st = _console_state.pop(item_id, None)
        if st and st["printed"]:
            print(f"[download] 100% of {_fmt_bytes(size)} in {_fmt_eta(time.time() - st['t0'])}  - {name}",
                  flush=True)


def guess_extension(content_type: str, url: str, kind: str = None) -> str:
    """Determine file extension from Content-Type header, URL, or asset kind."""
    ct = (content_type or "").lower().split(";")[0].strip()
    if ct in CONTENT_TYPE_EXT:
        return CONTENT_TYPE_EXT[ct]
    parsed = urlparse(url)
    ext = Path(unquote(parsed.path)).suffix
    if ext:
        return ext
    return {"css": ".css", "js": ".js"}.get(kind, ".bin")


_path_lock = threading.Lock()


def reserve_path(folder: Path, name: str) -> Path:
    """Create an empty file with a name that is unique inside folder (thread-safe)."""
    stem, suffix = os.path.splitext(name)
    with _path_lock:
        path = folder / name
        n = 1
        while path.exists():
            path = folder / f"{stem}_{n}{suffix}"
            n += 1
        path.touch()
        return path


def _label(path: Path, root) -> str:
    """Path shown in the UI: relative to the chosen destination folder."""
    if root:
        try:
            return Path(path).relative_to(root).as_posix()
        except ValueError:
            pass
    return Path(path).name


def _decode_body(body: bytes, content_type: str) -> str:
    m = re.search(r"charset=([\w-]+)", content_type or "", re.I)
    enc = m.group(1) if m else None
    if not enc:
        m2 = re.search(rb"""<meta[^>]+charset=["']?([\w-]+)""", body[:4096], re.I)
        enc = m2.group(1).decode("ascii", "ignore") if m2 else "utf-8"
    try:
        return body.decode(enc, errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


def _looks_like_html(body: bytes) -> bool:
    return bool(re.search(rb"<\s*(!doctype\s+html|html|head|body)\b", body[:2048], re.I))


def sanitize_filename(name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*]', '_', name)
    name = name.strip('. ')
    if not name:
        name = "download"
    return name[:200]


def _find_downloaded_file(dest_folder: Path) -> Path:
    """
    Find the newest file in dest_folder created within the last 120 seconds.
    Works regardless of whether yt-dlp reports the final filename.
    """
    try:
        files = list(dest_folder.iterdir())
    except OSError:
        return None

    now = time.time()
    candidates = []
    for f in files:
        if f.is_file():
            age = now - f.stat().st_mtime
            if age < 120:
                candidates.append((f.stat().st_mtime, f))

    if candidates:
        candidates.sort(reverse=True)
        return candidates[0][1]
    return None


PROGRESS_INTERVAL = 0.4  # seconds between progress writes to SQLite


class SpeedMeter:
    """Smoothed bytes/second for one file (exponential moving average, so the number
    does not jump around on every progress write)."""
    def __init__(self, start_bytes: int = 0):
        self.last_t = time.time()
        self.last_bytes = int(start_bytes)
        self.speed = 0.0

    def update(self, done_bytes: int) -> int:
        now = time.time()
        dt = now - self.last_t
        if dt <= 0:
            return int(self.speed)
        inst = max(0, int(done_bytes) - self.last_bytes) / dt
        self.speed = inst if self.speed == 0 else 0.6 * self.speed + 0.4 * inst
        self.last_t, self.last_bytes = now, int(done_bytes)
        return int(self.speed)


def _save_progress(conn, item_id: int, done: int, total: int, speed=None):
    """Store how many bytes of a file are downloaded so far (shown as a progress bar).
    `speed` (bytes/second) is stored too when given.

    yt-dlp calls its progress hook from worker threads when it downloads fragments
    concurrently (DASH/HLS). A sqlite3 connection may only be used in the thread that
    created it, so in that case we write through a short-lived connection of our own."""
    def _write(c):
        if speed is None:
            c.execute("UPDATE download_items SET bytes_done=?, bytes_total=? WHERE id=?",
                      (int(done), int(total), item_id))
        else:
            c.execute("UPDATE download_items SET bytes_done=?, bytes_total=?, speed_bps=? WHERE id=?",
                      (int(done), int(total), int(speed), item_id))
        c.commit()

    try:
        _write(conn)
    except sqlite3.ProgrammingError:      # "objects created in a thread can only be used in that same thread"
        c2 = None
        try:
            c2 = get_db()
            _write(c2)
        except sqlite3.Error:
            pass
        finally:
            if c2 is not None:
                c2.close()
    except sqlite3.Error:
        pass  # progress is cosmetic; never fail a download because of it


# ---------------------------------------------------------------------------
# Network problems: wait for the connection and resume (like a retry queue)
# ---------------------------------------------------------------------------

NET_CHECK_INTERVAL = 3        # seconds between "is the internet back?" checks while offline
RETRY_BASE_DELAY = 2          # first retry after 2s ...
RETRY_STEP = 3                # ... then 5s, 8s, 11s ... up to RETRY_MAX_DELAY
RETRY_MAX_DELAY = 30
MAX_SERVER_ERROR_RETRIES = 5  # 5xx / 429 answers are retried a few times, then given up
RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}
INTERNET_PROBES = (("1.1.1.1", 443), ("8.8.8.8", 53), ("9.9.9.9", 443))

NETWORK_ERROR_HINTS = (
    "timed out", "timeout", "connection", "name resolution", "getaddrinfo",
    "network is unreachable", "temporary failure", "remote end closed",
    "broken pipe", "reset by peer", "incompleteread", "incomplete read",
    "no route to host", "unreachable", "errno 11001", "errno 10060",
    "errno 10054", "errno 10053", "errno 10051", "eof occurred",
)


INTERRUPT_MESSAGES = {
    "cancel": "Download cancelled by user or server stopped",
    "pause": "Paused by user",
    "stop": "Stopped by user",
}


class DownloadCancelled(Exception):
    """
    A file was interrupted on purpose. mode says why:
      cancel - the whole batch was cancelled / the server stopped
      pause  - the user paused this file (partial data is kept, Resume continues it)
      stop   - the user stopped this file (partial data is deleted, Restart starts over)
    """
    def __init__(self, message: str = None, mode: str = "cancel"):
        super().__init__(message or INTERRUPT_MESSAGES.get(mode, INTERRUPT_MESSAGES["cancel"]))
        self.mode = mode


# Pause / Stop requests for single files: item_id -> "pause" | "stop"
ITEM_CONTROLS = {}
_item_ctl_lock = threading.Lock()


def set_item_control(item_id: int, mode: str):
    with _item_ctl_lock:
        ITEM_CONTROLS[item_id] = mode


def pop_item_control(item_id: int):
    with _item_ctl_lock:
        return ITEM_CONTROLS.pop(item_id, None)


# Files the user started by hand (clicked "pending"): they skip the queue and the
# "downloads at a time" limit. Files sent back to the queue by the user (clicked
# "downloading"): paused, then resumed at the end of the queue.
FORCED_ITEMS = set()
REQUEUING = set()
HELD_ITEMS = set()      # sent back to pending by the user: stays pending until they click it again
HOLD_MESSAGE = 'On hold - click "pending" to start it'


def hold_item(item_id: int):
    with _item_ctl_lock:
        HELD_ITEMS.add(item_id)


def unhold_item(item_id: int):
    with _item_ctl_lock:
        HELD_ITEMS.discard(item_id)


def is_held(item_id: int) -> bool:
    with _item_ctl_lock:
        return item_id in HELD_ITEMS


def force_item(item_id: int):
    with _item_ctl_lock:
        FORCED_ITEMS.add(item_id)


def unforce_item(item_id: int):
    with _item_ctl_lock:
        FORCED_ITEMS.discard(item_id)


def is_forced(item_id: int) -> bool:
    with _item_ctl_lock:
        return item_id in FORCED_ITEMS


def _interrupt_reason(batch_id: str, item_id: int = None):
    """None while the file may continue, otherwise 'cancel' | 'pause' | 'stop'."""
    if is_batch_cancelled(batch_id) or not is_server_running():
        return "cancel"
    if item_id is not None:
        with _item_ctl_lock:
            return ITEM_CONTROLS.get(item_id)
    return None


def _raise_if_interrupted(batch_id: str, item_id: int = None):
    reason = _interrupt_reason(batch_id, item_id)
    if reason:
        raise DownloadCancelled(mode=reason)


def internet_available() -> bool:
    """True when we can open a connection to a well-known public server."""
    for host, port in INTERNET_PROBES:
        try:
            with socket.create_connection((host, port), timeout=2):
                return True
        except OSError:
            continue
    return False


def is_network_error(exc: Exception) -> bool:
    """Connection lost / timed out / DNS failure ... anything that may fix itself."""
    if isinstance(exc, requests.exceptions.HTTPError):
        return False
    msg = str(exc).lower()
    if isinstance(exc, requests.exceptions.SSLError):
        return any(h in msg for h in ("eof", "reset", "timed out"))  # not certificate problems
    if isinstance(exc, (requests.exceptions.ConnectionError, requests.exceptions.Timeout,
                        requests.exceptions.ChunkedEncodingError, socket.timeout,
                        socket.gaierror, ConnectionError, TimeoutError)):
        return True
    return any(h in msg for h in NETWORK_ERROR_HINTS)


def http_status_of(exc: Exception):
    resp = getattr(exc, "response", None)
    return resp.status_code if isinstance(exc, requests.exceptions.HTTPError) and resp is not None else None


def is_retryable(exc: Exception) -> bool:
    """Worth continuing later with the manual Resume button."""
    return is_network_error(exc) or http_status_of(exc) in RETRY_STATUS or (
        http_status_of(exc) or 0) >= 500


def auto_resume_enabled(batch_id: str = None) -> bool:
    try:
        uid = None
        if batch_id:
            c = get_db()
            try:
                row = c.execute("SELECT owner FROM download_batches WHERE id=?", (batch_id,)).fetchone()
            finally:
                c.close()
            uid = row["owner"] if row else None
        return bool(get_settings(uid).get("auto_resume", True))
    except Exception:
        return True


def _sleep(batch_id: str, seconds: float, item_id: int = None):
    """Sleep, but wake up at once when the batch is cancelled / the file is paused or stopped."""
    end = time.time() + seconds
    while True:
        _raise_if_interrupted(batch_id, item_id)
        left = end - time.time()
        if left <= 0:
            return
        time.sleep(min(0.25, left))


def _set_waiting(conn, item_id: int, message: str, attempt: int = None):
    try:
        if attempt is None:
            conn.execute("UPDATE download_items SET status='waiting', error_message=? WHERE id=?",
                         (message, item_id))
        else:
            conn.execute("UPDATE download_items SET status='waiting', error_message=?, attempts=? WHERE id=?",
                         (message, attempt, item_id))
        conn.commit()
    except sqlite3.Error:
        pass


def wait_before_retry(conn, item_id: int, batch_id: str, fails: int, reason: str):
    """
    Block until it is time to try again (the retry queue):
      1. while the internet is down, check every NET_CHECK_INTERVAL seconds
      2. once it is up, count down a few seconds (longer after repeated failures)
    Raises DownloadCancelled when the batch is cancelled meanwhile.
    """
    went_offline = False
    while not internet_available():
        went_offline = True
        _set_waiting(conn, item_id,
                     f"No internet connection - waiting for it to come back (checking every {NET_CHECK_INTERVAL}s)",
                     fails + 1)
        _sleep(batch_id, NET_CHECK_INTERVAL, item_id)
    delay = 2 if went_offline else min(RETRY_BASE_DELAY + RETRY_STEP * fails, RETRY_MAX_DELAY)
    for left in range(delay, 0, -1):
        _set_waiting(conn, item_id, f"{reason} - resuming in {left}s (attempt {fails + 2})", fails + 1)
        _sleep(batch_id, 1, item_id)
    conn.execute("UPDATE download_items SET status='downloading', error_message=NULL WHERE id=?", (item_id,))
    conn.commit()


def retry_on_network_error(fn, conn, item_id: int, batch_id: str):
    """Run fn(); when the network fails, wait for it and run fn() again (until cancelled)."""
    fails = 0
    while True:
        try:
            return fn()
        except DownloadCancelled:
            raise
        except Exception as e:
            _raise_if_interrupted(batch_id, item_id)
            if not (is_network_error(e) and auto_resume_enabled(batch_id)):
                raise
            wait_before_retry(conn, item_id, batch_id, fails, "Connection lost")
            fails += 1


def _discard_files(paths):
    """Delete half-downloaded files (and yt-dlp's .part / .ytdl companions)."""
    for p in paths or []:
        if not p:
            continue
        for suffix in ("", ".part", ".ytdl"):
            try:
                Path(str(p) + suffix).unlink()
            except OSError:
                pass


def _settle_interrupt(conn, item_id: int, mode: str, done: int = 0, total: int = 0, info: dict = None):
    """Record how a file ended after cancel / pause / stop."""
    if mode in ("pause", "stop"):
        pop_item_control(item_id)
        conn.execute(
            """UPDATE download_items
               SET status=?, error_message=?, downloaded_at=?, bytes_done=?, bytes_total=?, resume_info=?
               WHERE id=?""",
            ("paused" if mode == "pause" else "stopped", INTERRUPT_MESSAGES[mode],
             datetime.utcnow().isoformat(), done, total,
             json.dumps(info) if info else None, item_id),
        )
        conn.commit()
    else:
        _fail_item(conn, item_id, INTERRUPT_MESSAGES["cancel"], done, total)


def _with_file_slot(impl, url, dest_folder, item_id, batch_id, *args, **kwargs):
    """Wait in the queue for a free download slot, then run the real download.
    While waiting the file stays 'pending' (shown as Queued)."""
    ticket = getattr(_TL, "ticket", None)
    _TL.ticket = None
    if is_held(item_id):
        # the user sent this file back to pending: it must not block the line while it waits
        if ticket is not None:
            FILE_GATE.discard(ticket)
        while is_held(item_id) and _interrupt_reason(batch_id, item_id) is None:
            time.sleep(0.25)
        unhold_item(item_id)     # released by a click, or interrupted (pause / stop / cancel)
        ticket = None
    if ticket is None:
        ticket = FILE_GATE.ticket()
    got = FILE_GATE.wait(ticket, abort=lambda: _interrupt_reason(batch_id, item_id) is not None,
                         force=lambda: is_forced(item_id))
    try:
        # if the wait was aborted (cancel / pause / stop) the real function settles that
        return impl(url, dest_folder, item_id, batch_id, *args, **kwargs)
    finally:
        # NB: the hold flag is NOT cleared here. When a running download is sent back to
        # pending it ends through this block, and the hold must survive until it is resumed.
        unforce_item(item_id)
        if got:
            FILE_GATE.release()


def download_file(url, dest_folder, item_id, batch_id, *args, **kwargs):
    return _with_file_slot(_download_file_impl, url, dest_folder, item_id, batch_id, *args, **kwargs)


def download_video(url, dest_folder, item_id, batch_id, *args, **kwargs):
    return _with_file_slot(_download_video_impl, url, dest_folder, item_id, batch_id, *args, **kwargs)


def _download_video_impl(url: str, dest_folder: Path, item_id: int, batch_id: str,
                   quality: str = "best", root: Path = None, name_prefix: str = ""):
    """Download a video using yt-dlp Python API and update the database."""
    reason = _interrupt_reason(batch_id, item_id)
    if reason:     # cancelled / paused / stopped before it even started
        conn = get_db()
        _settle_interrupt(conn, item_id, reason,
                          info={"kind": "video", "dir": str(dest_folder), "quality": quality,
                                "prefix": name_prefix})
        conn.close()
        return

    # Record files that existed before the download
    before_files = set()
    try:
        before_files = {f.name for f in dest_folder.iterdir() if f.is_file()}
    except OSError:
        pass

    auto = auto_resume_enabled(batch_id)
    conn = get_db()
    try:
        conn.execute("UPDATE download_items SET status='downloading', file_type='video', error_message=NULL, resume_info=NULL WHERE id=?", (item_id,))
        conn.commit()
        dest_folder.mkdir(parents=True, exist_ok=True)

        # name_prefix numbers playlist videos ("01 - "); % is special in yt-dlp templates
        output_template = str(dest_folder / (name_prefix.replace("%", "%%") + "%(title)s.%(ext)s"))

        # Build format string based on quality
        if quality == "720p":
            format_str = "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/best[height<=720]"
        elif quality == "480p":
            format_str = "bestvideo[height<=480][ext=mp4]+bestaudio[ext=m4a]/best[height<=480]"
        elif quality == "audio":
            format_str = "bestaudio[ext=m4a]/bestaudio"
        else:
            format_str = "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best"

        streams = {}          # filename -> [done, total]  (video and audio are separate streams)
        planned = [0]         # size of all streams together, known up front from the chosen formats
        touched = set()       # every file yt-dlp writes (to clean up on Stop)
        last_write = [0.0]

        title_saved = [False]

        def _note_title(info_dict):
            """Show the video's title in the table as soon as yt-dlp knows it (it is called
            from the match filter and from the progress hook, possibly from worker threads)."""
            if title_saved[0] or not info_dict:
                return
            title = (info_dict.get("title") or "").strip()
            if not title:
                return
            title_saved[0] = True
            c2 = None
            try:
                c2 = get_db()
                c2.execute("UPDATE download_items SET file_name=? WHERE id=? AND status!='completed'",
                           (name_prefix + title, item_id))
                c2.commit()
            except sqlite3.Error:
                title_saved[0] = False
            finally:
                if c2 is not None:
                    c2.close()

        def _title_filter(info_dict, *, incomplete=False):
            try:
                _note_title(info_dict)
            except Exception:
                pass
            return None          # never filters anything out

        def _progress_hook(d):
            _raise_if_interrupted(batch_id, item_id)
            _note_title(d.get("info_dict"))
            for key in ("filename", "tmpfilename"):
                if d.get(key):
                    touched.add(d[key])
            name = d.get("filename") or d.get("tmpfilename") or "stream"
            fmts = (d.get("info_dict") or {}).get("requested_formats") or []
            if fmts:    # video + audio: the full size is known before the second stream starts
                planned[0] = max(planned[0], sum((f.get("filesize") or f.get("filesize_approx") or 0)
                                                 for f in fmts))
            done = d.get("downloaded_bytes") or 0
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            if d.get("status") == "finished":
                total = done
            streams[name] = [done, max(total, done) if d.get("status") == "finished" else total]
            now_t = time.time()
            if d.get("status") == "finished" or now_t - last_write[0] >= PROGRESS_INTERVAL:
                last_write[0] = now_t
                seen_total = sum(max(v[1], v[0]) for v in streams.values())
                _save_progress(conn, item_id,
                               sum(v[0] for v in streams.values()),
                               max(seen_total, planned[0]),
                               0 if d.get("status") == "finished" else (d.get("speed") or 0))

        ydl_opts = {
            "format": format_str,
            "outtmpl": output_template,
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "merge_output_format": "mp4",
            "progress_hooks": [_progress_hook],
            "match_filter": _title_filter,   # gives us the title before the download starts
            "continuedl": True,          # continue half-downloaded .part files
            "socket_timeout": 30,
            "retries": 3,                # our own retry queue below handles longer outages
            "fragment_retries": 3,
            "concurrent_fragment_downloads": 4,   # DASH/HLS: fetch several fragments at once
            "http_chunk_size": 10 * 1024 * 1024,  # ranged requests: avoids per-connection throttling on some CDNs
        }

        proxy = get_settings().get("proxy")
        if proxy:
            ydl_opts["proxy"] = proxy
        extra = site_headers(url)                 # e.g. gofile login cookie
        if extra:
            ydl_opts["http_headers"] = extra
        if COOKIES_FILE.is_file():
            ydl_opts["cookiefile"] = str(COOKIES_FILE)

        if quality == "audio":
            ydl_opts["postprocessors"] = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
            }]

        import yt_dlp
        fails = 0
        last_done = 0
        while True:
            try:
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    _raise_if_interrupted(batch_id, item_id)
                    info = ydl.extract_info(url, download=True)
                if info is None:
                    raise Exception("yt-dlp could not extract video info")
                break
            except DownloadCancelled:
                raise
            except Exception as e:
                _raise_if_interrupted(batch_id, item_id)     # also catches errors yt-dlp wrapped
                if not (auto and is_network_error(e)):
                    raise
                done_now = sum(v[0] for v in streams.values())
                if done_now > last_done:
                    fails = 0                 # still making progress
                last_done = done_now
                wait_before_retry(conn, item_id, batch_id, fails, "Connection lost")
                fails += 1                    # yt-dlp continues the .part file by itself

        # Best source of truth: the path yt-dlp reports for the final (merged) file
        downloaded_file = None
        try:
            for rd in info.get("requested_downloads") or []:
                fp = rd.get("filepath")
                if fp and Path(fp).exists():
                    downloaded_file = Path(fp)
                    break
        except Exception:
            downloaded_file = None

        # Otherwise: anything new compared to before the download
        try:
            after_files = {f for f in dest_folder.iterdir() if f.is_file()}
            new_files = after_files - {dest_folder / name for name in before_files}
            for f in after_files:
                age = time.time() - f.stat().st_mtime
                if age < 120 and f not in (dest_folder / name for name in before_files):
                    new_files.add(f)
            if name_prefix:      # several playlist videos share this folder: only look at ours
                new_files = {f for f in new_files if f.name.startswith(name_prefix)}

            if new_files and not downloaded_file:
                downloaded_file = max(new_files, key=lambda f: f.stat().st_mtime)
        except OSError:
            pass

        # Fallback: scan all files in folder for recent ones
        if not downloaded_file:
            downloaded_file = _find_downloaded_file(dest_folder)

        if downloaded_file and downloaded_file.exists():
            file_size = downloaded_file.stat().st_size
            ext = downloaded_file.suffix.lower()
            file_type = "video" if ext != ".mp3" else "audio"

            now = datetime.utcnow().isoformat()
            conn.execute(
                """UPDATE download_items
                   SET status='completed', file_type=?, file_name=?,
                       file_size=?, downloaded_at=?, bytes_done=?, bytes_total=?,
                       error_message=NULL, resume_info=NULL
                   WHERE id=?""",
                (file_type, _label(downloaded_file, root), file_size, now, file_size, file_size, item_id),
            )
            conn.commit()
        else:
            now = datetime.utcnow().isoformat()
            conn.execute(
                """UPDATE download_items
                   SET status='completed', file_type='video',
                   file_name=?, downloaded_at=?
                   WHERE id=?""",
                ("(video downloaded)", now, item_id),
            )
            conn.commit()

    except Exception as e:
        done_now = sum(v[0] for v in streams.values()) if "streams" in locals() else 0
        total_now = sum(max(v[1], v[0]) for v in streams.values()) if "streams" in locals() else 0
        base = {"kind": "video", "dir": str(dest_folder), "quality": quality, "prefix": name_prefix}
        mode = e.mode if isinstance(e, DownloadCancelled) else None
        if mode == "pause":
            # the .part files stay on disk; Resume starts yt-dlp again and it continues
            base["files"] = sorted(touched) if "touched" in locals() else []
            _settle_interrupt(conn, item_id, "pause", done_now, total_now, base)
        elif mode == "stop":
            _discard_files(touched if "touched" in locals() else [])
            _settle_interrupt(conn, item_id, "stop", 0, 0, base)
        elif mode == "cancel":
            _settle_interrupt(conn, item_id, "cancel", done_now, total_now)
        else:
            info = None
            if is_network_error(e):
                info = dict(base, files=sorted(touched) if "touched" in locals() else [])
            elif "touched" in locals():
                _discard_files(touched)        # cannot be resumed: do not leave half files eating the disk
            _fail_item(conn, item_id, _friendly_error(e) if info else str(e), resume_info=info)
    finally:
        conn.close()


def _friendly_error(e: Exception, done: int = 0) -> str:
    """Short message for the table; the raw error stays readable in the tooltip/log."""
    status = http_status_of(e)
    if status is not None and (status in RETRY_STATUS or status >= 500):
        where = f"Server error {status}"
    elif is_network_error(e):
        where = "Connection lost"
    else:
        return str(e)
    if done > 0:
        size = f"{done / 1048576:.1f} MB" if done >= 1048576 else f"{done / 1024:.0f} KB"
        return f"{where} after {size} - click Resume to continue from there"
    return f"{where} - click Resume to try again"


def _fail_item(conn, item_id: int, message: str, done: int = 0, total: int = 0, resume_info: dict = None):
    conn.execute(
        """UPDATE download_items
           SET status='failed', error_message=?, downloaded_at=?, bytes_done=?, bytes_total=?, resume_info=?
           WHERE id=?""",
        (message[:500], datetime.utcnow().isoformat(), done, total,
         json.dumps(resume_info) if resume_info else None, item_id),
    )
    conn.commit()


def _download_file_impl(url: str, dest_folder: Path, item_id: int, batch_id: str,
                  referer: str = None, kind: str = None, prefetched=None,
                  root: Path = None, resume_path: str = None, browser_fallback: bool = False):
    """
    Download a single file and update the database.
      referer     - page the file was found on (sent as the Referer header)
      kind        - known asset kind (image/css/js/...); skips type guessing
      prefetched  - (bytes, content_type) already downloaded; skips the request
      root        - destination folder; file names in the UI are shown relative to it
      resume_path - half-downloaded file to continue (manual Resume)

    When the connection drops the file is kept and the request is repeated with a
    Range header, so it continues from the last byte instead of starting again.
    """
    reason = _interrupt_reason(batch_id, item_id)
    if reason:     # cancelled / paused / stopped before it even started
        conn = get_db()
        _settle_interrupt(conn, item_id, reason,
                          info={"kind": "file", "dir": str(dest_folder), "path": resume_path})
        conn.close()
        return

    auto = auto_resume_enabled(batch_id)
    conn = get_db()
    if prefetched is None:
        try:
            check_public_url(url)
        except ValueError as e:
            conn.execute("UPDATE download_items SET status='failed', error_message=?, downloaded_at=? WHERE id=?",
                         (str(e), datetime.utcnow().isoformat(), item_id))
            conn.commit()
            conn.close()
            return
    resp = None
    filepath = Path(resume_path) if resume_path and Path(resume_path).exists() else None
    total_size = filepath.stat().st_size if filepath else 0   # bytes already on disk
    expected = 0
    file_type = None
    validator = None          # ETag / Last-Modified: makes sure the file did not change between attempts
    fails = server_fails = 0
    html_tries = 0            # times the server answered with a web page instead of the file
    refresh_site = False      # ask the site for a fresh login (gofile) on the next request
    try:
        conn.execute("""UPDATE download_items SET status='downloading', error_message=NULL, resume_info=NULL,
                        bytes_done=?, bytes_total=0, speed_bps=0 WHERE id=?""", (total_size, item_id))
        conn.commit()

        while True:
            at_start = total_size
            try:
                if prefetched is not None:
                    body, content_type = prefetched
                    expected = len(body)
                    total_size = 0
                else:
                    headers = _headers(referer)
                    headers["Accept-Encoding"] = "identity"   # exact byte counts, safe to resume
                    headers.update(site_headers(url, refresh=refresh_site))   # e.g. gofile login cookie
                    refresh_site = False
                    if total_size > 0 and filepath is not None:
                        headers["Range"] = f"bytes={total_size}-"
                        if validator:
                            headers["If-Range"] = validator
                    resp = HTTP.get(url, headers=headers, stream=True, timeout=(15, REQUEST_TIMEOUT))

                    if browser_fallback and total_size == 0 and _is_blocked(resp):
                        # refused (e.g. Cloudflare): ask the real browser for the same file
                        got = _browser_fetch(url, referer)
                        if got is not None:
                            resp.close()
                            resp = None
                            prefetched = got        # next loop turn saves these bytes
                            continue

                    if resp.status_code == 416:      # we asked for bytes past the end
                        m = re.match(r"\s*bytes\s+\*/(\d+)", resp.headers.get("Content-Range", ""))
                        resp.close()
                        resp = None
                        if m and int(m.group(1)) == total_size:
                            break                    # the file was already complete
                        total_size = 0               # something changed: start over
                        continue

                    resp.raise_for_status()
                    content_type = resp.headers.get("Content-Type", "")
                    if kind is None and total_size == 0 and _is_web_page_for_file(url, content_type):
                        # a login / "click to download" page, not the file: never save it as a video
                        resp.close()
                        resp = None
                        html_tries += 1
                        if html_tries == 1:
                            refresh_site = True          # one more try: fresh login + the site as referer
                            if not referer:
                                p = urlparse(url)
                                referer = f"{p.scheme}://{p.netloc}/"
                            continue
                        raise Exception(
                            "The server sent a web page instead of the file. The link probably needs a login "
                            "or cookies (export them to a cookies.txt next to app.py), or it is not a direct link.")
                    resumed = total_size > 0 and resp.status_code == 206
                    if not resumed:
                        total_size = 0               # fresh start (or server ignored Range)
                    if resumed:
                        m = re.search(r"/(\d+)\s*$", resp.headers.get("Content-Range", ""))
                        expected = int(m.group(1)) if m else 0
                    else:
                        try:
                            expected = int(resp.headers.get("Content-Length") or 0)
                        except ValueError:
                            expected = 0
                    if resp.headers.get("Content-Encoding", "identity").lower() != "identity":
                        expected = 0                 # compressed: Content-Length is not the file size
                    if not validator:
                        etag = resp.headers.get("ETag", "")
                        validator = etag if etag and not etag.startswith("W/") else resp.headers.get("Last-Modified")

                if file_type is None:
                    ext = guess_extension(content_type, url, kind)
                    if kind:
                        file_type = KIND_FILE_TYPE.get(kind, kind)
                    elif ext in IMAGE_EXTENSIONS or "image" in content_type:
                        file_type = "image"
                    elif ext in VIDEO_EXTENSIONS or "video" in content_type:
                        file_type = "video"
                    else:
                        file_type = classify_url(url)

                if filepath is None:
                    parsed = urlparse(url)
                    original_name = sanitize_filename(Path(unquote(parsed.path)).name)
                    if not original_name or original_name == "download":
                        original_name = f"file_{item_id}"
                    if not Path(original_name).suffix:
                        original_name += ext
                    dest_folder.mkdir(parents=True, exist_ok=True)
                    filepath = reserve_path(dest_folder, original_name)

                # show the file's name in the table right away (not only when it is finished)
                try:
                    conn.execute("UPDATE download_items SET file_name=? WHERE id=? AND status!='completed'",
                                 (_label(filepath, root), item_id))
                    conn.commit()
                except sqlite3.Error:
                    pass

                _save_progress(conn, item_id, total_size, expected, 0)
                last_write = 0.0
                meter = SpeedMeter(total_size)
                with open(filepath, "ab" if total_size > 0 else "wb") as f:
                    if resp is None:
                        f.write(body)
                        total_size = len(body)
                    else:
                        for chunk in resp.iter_content(CHUNK_SIZE):
                            _raise_if_interrupted(batch_id, item_id)
                            f.write(chunk)
                            total_size += len(chunk)
                            now_t = time.time()
                            if now_t - last_write >= PROGRESS_INTERVAL:
                                last_write = now_t
                                _spd = meter.update(total_size)
                                _save_progress(conn, item_id, total_size, expected, _spd)
                                console_progress(item_id, filepath.name, total_size, expected, _spd)
                if resp is not None and expected and total_size < expected:
                    raise requests.exceptions.ChunkedEncodingError(
                        "Connection closed before the whole file arrived")
                break

            except DownloadCancelled:
                raise
            except Exception as e:
                if resp is not None:
                    resp.close()
                    resp = None
                _raise_if_interrupted(batch_id, item_id)
                status = http_status_of(e)
                if status is not None and (status in RETRY_STATUS or status >= 500):
                    server_fails += 1
                    if server_fails > MAX_SERVER_ERROR_RETRIES:
                        raise
                    reason = f"Server error {status}"
                elif is_network_error(e):
                    reason = "Connection lost"
                else:
                    raise
                if not auto:
                    raise
                if filepath is not None:      # what is on disk is the true progress
                    try:
                        total_size = filepath.stat().st_size
                    except OSError:
                        total_size = 0
                if total_size > at_start:
                    fails = 0                 # we are still making progress
                _save_progress(conn, item_id, total_size, expected)
                wait_before_retry(conn, item_id, batch_id, fails, reason)
                fails += 1

        if filepath is None:   # nothing to save (e.g. the 416 shortcut on an unknown file)
            raise Exception("Nothing was downloaded")
        if file_type is None:
            file_type = KIND_FILE_TYPE.get(kind, kind) if kind else classify_url(url)
        final_size = filepath.stat().st_size
        console_done(item_id, filepath.name, final_size)
        conn.execute(
            """UPDATE download_items
               SET status='completed', file_type=?, file_name=?, file_size=?, downloaded_at=?,
                   bytes_done=?, bytes_total=?, error_message=NULL, resume_info=NULL
               WHERE id=?""",
            (file_type, _label(filepath, root), final_size, datetime.utcnow().isoformat(),
             final_size, final_size, item_id),
        )
        conn.commit()

    except Exception as e:
        info = None
        cancelled = isinstance(e, DownloadCancelled)
        mode = e.mode if cancelled else None
        if filepath is not None:
            try:
                total_size = filepath.stat().st_size
            except OSError:
                total_size = 0
        if mode == "pause":
            # keep what we have; Resume continues from this byte
            has_data = filepath is not None and total_size > 0
            if filepath is not None and not has_data:
                _discard_files([filepath])
            _settle_interrupt(conn, item_id, "pause", total_size, expected,
                              {"kind": "file", "dir": str(dest_folder),
                               "path": str(filepath) if has_data else None})
            return
        if mode == "stop":
            _discard_files([filepath] if filepath is not None else [])
            _settle_interrupt(conn, item_id, "stop", 0, expected,
                              {"kind": "file", "dir": str(dest_folder), "path": None})
            return
        if not cancelled and is_retryable(e):
            # keep the partial file so the Resume button can continue it
            info = {"kind": "file", "dir": str(dest_folder),
                    "path": str(filepath) if filepath is not None and total_size > 0 else None}
        if filepath is not None and info is None:   # don't leave empty / half-written files behind
            try:
                filepath.unlink()
            except OSError:
                pass
            total_size = 0
        elif filepath is not None and total_size == 0:
            try:
                filepath.unlink()
            except OSError:
                pass
        _fail_item(conn, item_id, _friendly_error(e, total_size) if info else str(e),
                   total_size, expected, info)
    finally:
        if resp is not None:
            resp.close()
        conn.close()


# ---------------------------------------------------------------------------
# Page scanning: find and download everything a web page uses
# ---------------------------------------------------------------------------

_dir_lock = threading.Lock()


def _page_slug(url: str) -> str:
    """Folder name for a page: host + path, e.g. 'example.com_blog_my-post'."""
    p = urlparse(url)
    path = unquote(p.path).strip("/")
    path = re.sub(r"(^|/)(index|default)\.(html?|php|aspx?|jsp)$", "", path, flags=re.I)
    path = re.sub(r"\.(html?|php|aspx?|jsp)$", "", path, flags=re.I)
    slug = (p.hostname or "page") + (("_" + path.strip("/")) if path.strip("/") else "")
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", slug).strip("._")
    if p.query:
        slug += "_" + hashlib.md5(p.query.encode()).hexdigest()[:6]
    return slug[:80] or "page"


def _fresh_dir(root: Path, slug: str) -> Path:
    """Create a new folder for a page; never reuse one from an earlier run."""
    with _dir_lock:
        d, n = root / slug, 2
        while d.exists():
            d = root / f"{slug}_{n}"
            n += 1
        d.mkdir(parents=True)
        return d


def _read_capped(resp, limit: int) -> bytes:
    data = bytearray()
    for chunk in resp.iter_content(CHUNK_SIZE):
        data.extend(chunk)
        if len(data) > limit:
            raise Exception(f"Larger than {limit // (1024 * 1024)} MB - not scanned")
    return bytes(data)


def _fetch_css(url: str, referer: str, browser_fallback: bool = False):
    """Download a stylesheet into memory. Returns (bytes, content_type, text)."""
    r = HTTP.get(url, headers=_headers(referer, "text/css,*/*;q=0.1"),
                     stream=True, timeout=30)
    try:
        if browser_fallback and _is_blocked(r):
            got = _browser_fetch(url, referer, MAX_CSS_BYTES)
            if got is not None:
                return got[0], got[1], _decode_body(got[0], got[1])
        r.raise_for_status()
        ctype = r.headers.get("Content-Type", "")
        body = _read_capped(r, MAX_CSS_BYTES)
    finally:
        r.close()
    return body, ctype, _decode_body(body, ctype)


def _network_assets(resources, used_only: bool):
    """Media the browser saw loading (videos / streams always; images only when not 'used only')."""
    out = []
    for url, rtype, status in resources or []:
        if status >= 400 or not url.lower().startswith(("http://", "https://")):
            continue
        kind = crawler.kind_from_url(url)
        if kind in ("video", "stream") or rtype == "media":
            out.append((url, kind if kind in ("video", "stream") else "video"))
        elif rtype == "image" and not used_only:
            out.append((url, "image"))
    return out


def discover_assets(html: str, page_url: str, opts: dict, prefetched: dict, extra=None):
    """
    Find the files a page uses, filtered by the options the user picked.
    Stylesheets are opened too, so images/fonts referenced inside CSS
    (background-image, @font-face, @import) are found as well. With the
    "used only" option, CSS images are kept only when a rule that uses them
    matches an element on this page.
    Returns ([(url, kind)], info) where info = {"skipped_embeds": n}.
    """
    types = opts["asset_types"]
    used_only = opts.get("used_only", True)
    scan = crawler.PageScan(html, page_url, used_only=used_only)
    assets = list(scan.assets)
    if extra:                       # files the browser saw loading but the HTML does not mention
        assets.extend(crawler._finalise(scan.base, extra))

    if types & {"css", "images", "fonts"}:
        queue = [(u, 0) for u, k in assets if k == "css"]
        seen_css = {u for u, _ in queue}
        while queue and len(seen_css) <= MAX_CSS_FILES:
            css_url, depth = queue.pop(0)
            try:
                body, ctype, text = _fetch_css(css_url, page_url, opts.get("js_render") != "off")
            except Exception:
                continue  # the download step will report the failure
            if "css" in types:
                prefetched[css_url] = (body, ctype)
            imports, found = crawler.extract_css_assets(text, css_url, scan.dom)
            for u in imports:
                if u not in seen_css and depth < 2:
                    seen_css.add(u)
                    queue.append((u, depth + 1))
                    assets.append((u, "css"))
            assets.extend(found)

    site = (urlparse(page_url).hostname or "").lower()
    if site.startswith("www."):
        site = site[4:]

    info = {"skipped_embeds": 0}

    def allowed(url, kind):
        if kind in ("embed", "stream"):
            if "videos" in types and not opts["embedded_videos"]:
                info["skipped_embeds"] += 1
            return "videos" in types and opts["embedded_videos"]
        if crawler.KIND_TO_TYPE[kind] not in types:
            return False
        if opts["same_site"]:
            host = (urlparse(url).hostname or "").lower()
            return host == site or host.endswith("." + site) or host == "www." + site
        return True

    result, seen = [], set()
    for url, kind in assets:
        if (url, kind) not in seen:
            seen.add((url, kind))
            if allowed(url, kind):
                result.append((url, kind))
    return result, info


def process_page(batch_id: str, item_id: int, url: str, root: Path, opts: dict):
    """
    Open a page, save it (if HTML is selected), then download every selected
    asset type it uses into  <root>/<page-name>/{images,videos,css,js,fonts,documents}.
    If the URL turns out to be a file rather than a web page, it is simply downloaded.
    """
    if is_batch_cancelled(batch_id):
        conn = get_db()
        now = datetime.utcnow().isoformat()
        conn.execute(
            """UPDATE download_items
               SET status='failed', error_message='Cancelled by user', downloaded_at=?
               WHERE id=?""",
            (now, item_id),
        )
        conn.commit()
        conn.close()
        return

    conn = get_db()
    try:
        def fetch_page():
            resp = HTTP.get(url, headers=_headers(accept=HTML_ACCEPT), stream=True,
                                timeout=(15, REQUEST_TIMEOUT))
            try:
                if _is_blocked(resp):
                    raise SiteBlocked(resp.status_code)
                resp.raise_for_status()
                ctype = resp.headers.get("Content-Type", "")
                html_like = ("html" in ctype.lower() or not ctype
                             or ctype.lower().startswith("text/plain"))
                body = _read_capped(resp, MAX_HTML_BYTES) if html_like else None
                return ctype, resp.url, html_like, body
            finally:
                resp.close()

        # waits for the connection and tries again when the network is down
        mode = opts["js_render"]            # off | auto | always
        blocked = None                      # HTTP status when the plain request was refused
        try:
            ctype, final_url, html_like, body = retry_on_network_error(fetch_page, conn, item_id, batch_id)
        except SiteBlocked as e:
            if mode == "off":
                raise Exception(f"{e.status} Forbidden - the site refuses automated downloads. Set "
                                "\"JavaScript pages\" to Auto or Always to open it in a real browser.")
            blocked = e.status
            ctype, final_url, html_like, body = "text/html", url, True, b""

        if html_like and not blocked and "html" not in ctype.lower() and not _looks_like_html(body):
            html_like = False

        if not html_like:
            # Not a web page (image, pdf, video...): download it as a plain file.
            download_file(url, root, item_id, batch_id, root=root,
                          prefetched=(body, ctype) if body is not None else None)
            return

        html = _decode_body(body, ctype) if not blocked else ""
        notes, rendered = [], None
        wants_browser = blocked or mode == "always" or (mode == "auto" and crawler.looks_js_dependent(html))
        if mode != "off" and wants_browser:
            try:
                apply_network_settings()
                rendered = realbrowser.render(final_url if not blocked else url)
            except realbrowser.BrowserUnavailable as e:
                if blocked:
                    raise Exception(f"Blocked by the site (HTTP {blocked}). {e}")
                notes.append("This page fills itself in with JavaScript, so some files may be missing. "
                             + str(e))
            except realbrowser.BrowserError as e:
                if blocked:
                    raise Exception(f"Blocked by the site (HTTP {blocked}). {e}")
                notes.append(f"Could not load the page in the browser ({e}); only its plain HTML was scanned")
            else:
                html, final_url = rendered.html, rendered.url
                body = html.encode("utf-8")
        page_dir = _fresh_dir(root, _page_slug(final_url))

        # 1) the page itself
        if "html" in opts["asset_types"]:
            (page_dir / "index.html").write_bytes(body)
            page_type, page_name, page_size = "html", _label(page_dir / "index.html", root), len(body)
        else:
            page_type, page_name, page_size = "page", _label(page_dir, root) + "/", 0

        # 2) everything the page uses
        prefetched = {}
        extra = _network_assets(rendered.resources, opts.get("used_only", True)) if rendered else None
        assets, info = discover_assets(html, final_url, opts, prefetched, extra)
        note = None
        if info["skipped_embeds"]:
            note = (f"{info['skipped_embeds']} embedded video(s) / stream(s) found but skipped - tick "
                    "\"Also download embedded YouTube / Vimeo videos and streams\" to download them")
        elif not assets and opts["asset_types"] - {"html"}:
            note = ("No matching files found on this page" if rendered else
                    "No matching files found on this page (it may build its content with JavaScript - "
                    "set \"JavaScript pages\" to Always)")
        if len(assets) > MAX_ASSETS_PER_PAGE:
            note = f"Page has {len(assets)} files - only the first {MAX_ASSETS_PER_PAGE} were downloaded"
            assets = assets[:MAX_ASSETS_PER_PAGE]
        note = " · ".join(n for n in notes + [note] if n) or None

        tasks = []
        for asset_url, kind in assets:
            cur = conn.execute(
                "INSERT INTO download_items (batch_id, url, page_url, file_type) VALUES (?, ?, ?, ?)",
                (batch_id, asset_url, url, KIND_FILE_TYPE.get(kind, kind)),
            )
            tasks.append((cur.lastrowid, asset_url, kind))
        conn.execute(
            """UPDATE download_items
               SET status='completed', file_type=?, file_name=?, file_size=?,
                   error_message=?, downloaded_at=?, bytes_done=?, bytes_total=?
               WHERE id=?""",
            (page_type, page_name, page_size, note, datetime.utcnow().isoformat(),
             page_size, page_size, item_id),
        )
        conn.commit()

        def run_asset(pair):
            task, ticket = pair
            iid, asset_url, kind = task
            try:
                if is_batch_cancelled(batch_id) or not is_server_running():
                    return
                _TL.ticket = ticket          # this file's place in the download queue
                folder = page_dir / ASSET_SUBDIRS[kind]
                if kind in ("embed", "stream"):
                    download_video(asset_url, folder, iid, batch_id,
                                   opts["video_quality"], root=root)
                else:
                    download_file(asset_url, folder, iid, batch_id, referer=final_url,
                                  kind=kind, prefetched=prefetched.get(asset_url), root=root,
                                  browser_fallback=opts["js_render"] != "off")
            except Exception as e:  # download_* handle their own errors; this is a last resort
                c = get_db()
                c.execute("UPDATE download_items SET status='failed', error_message=? WHERE id=?",
                          (str(e)[:500], iid))
                c.commit()
                c.close()
            finally:
                _TL.ticket = None
                FILE_GATE.discard(ticket)    # no-op when the download already used it
                c = get_db()
                sync_batch_counts(c, batch_id)
                c.close()

        # places in the queue are taken in page order, so files download in that order
        pairs = [(t, FILE_GATE.ticket()) for t in tasks]
        with ThreadPoolExecutor(max_workers=WORKER_THREADS) as pool:
            list(pool.map(run_asset, pairs))

    except Exception as e:
        conn.execute(
            """UPDATE download_items
               SET status='failed', error_message=?, downloaded_at=?
               WHERE id=?""",
            (str(e)[:500], datetime.utcnow().isoformat(), item_id),
        )
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Batch processing
# ---------------------------------------------------------------------------

VIDEO_QUALITIES = {"best", "720p", "480p", "audio"}


def normalize_options(raw) -> dict:
    """Validate the options sent by the browser and fill in defaults."""
    raw = raw if isinstance(raw, dict) else {}
    requested = raw.get("asset_types") or []
    types = {t for t in requested if t in crawler.ASSET_TYPES}
    if "all" in requested or not types:
        types = set(crawler.ASSET_TYPES)
    link_mode = raw.get("link_mode")
    return {
        "link_mode": link_mode if link_mode in ("auto", "pages", "direct") else "auto",
        "asset_types": types,
        "same_site": bool(raw.get("same_site", False)),
        "embedded_videos": bool(raw.get("embedded_videos", False)),
        "used_only": bool(raw.get("used_only", True)),
        "js_render": raw.get("js_render") if raw.get("js_render") in ("off", "auto", "always") else "auto",
        "video_quality": raw.get("video_quality") if raw.get("video_quality") in VIDEO_QUALITIES else "best",
    }


def resolve_route(url: str, hint: str, link_mode: str) -> str:
    """Decide how one link is handled: 'page', 'video' (yt-dlp) or 'direct' file."""
    if hint == "page":
        return "page"
    if hint in ("video", "audio"):      # "audio" = same downloader, sound only (mp3)
        return "video"
    if hint == "image":
        return "direct"
    # hint == "auto": follow the global "link type" choice
    if is_video_platform(url):
        return "video"
    if link_mode == "pages":
        return "page"
    if link_mode == "direct":
        return "direct"
    # auto-detect: obvious image/video files are downloaded directly,
    # everything else is treated as a web page and scanned.
    return "direct" if classify_url(url) in ("image", "video") else "page"


def batch_counts(conn, batch_id: str) -> dict:
    """Live totals for a batch, computed from its items."""
    row = conn.execute(
        """SELECT
            COUNT(*) AS total,
            COALESCE(SUM(status='completed'), 0) AS success,
            COALESCE(SUM(status IN ('failed','stopped')), 0) AS failed,
            COALESCE(SUM(status='downloading'), 0) AS downloading,
            COALESCE(SUM(status='pending'), 0) AS pending,
            COALESCE(SUM(status='waiting'), 0) AS waiting,
            COALESCE(SUM(status='paused'), 0) AS paused,
            COALESCE(SUM(status IN ('failed','paused') AND resume_info IS NOT NULL), 0) AS resumable,
            COALESCE(SUM(file_type='image'), 0) AS images,
            COALESCE(SUM(file_type IN ('video','audio')), 0) AS videos,
            COALESCE(SUM(file_type IN ('html','page')), 0) AS pages,
            COALESCE(SUM(file_type='document'), 0) AS documents,
            COALESCE(SUM(file_type NOT IN ('image','video','audio','html','page','document') AND file_type IS NOT NULL), 0) AS other,
            COALESCE(SUM(file_type='image' AND status='completed'), 0) AS images_done,
            COALESCE(SUM(file_type IN ('video','audio') AND status='completed'), 0) AS videos_done,
            COALESCE(SUM(file_type IN ('html','page') AND status='completed'), 0) AS pages_done,
            COALESCE(SUM(file_type='document' AND status='completed'), 0) AS documents_done,
            COALESCE(SUM(file_type NOT IN ('image','video','audio','html','page','document') AND file_type IS NOT NULL AND status='completed'), 0) AS other_done
           FROM download_items WHERE batch_id=?""",
        (batch_id,),
    ).fetchone()
    return {
        "total_links": row["total"],
        "total_success": row["success"],
        "total_failed": row["failed"],
        "downloading": row["downloading"],
        "pending": row["pending"],
        "waiting": row["waiting"],
        "paused": row["paused"],
        "resumable": row["resumable"],
        "total_images": row["images"],
        "total_videos": row["videos"],
        "total_pages": row["pages"],
        "total_documents": row["documents"],
        "total_other": row["other"],
        "images_done": row["images_done"],
        "videos_done": row["videos_done"],
        "pages_done": row["pages_done"],
        "other_done": row["other_done"],
    }


def sync_batch_counts(conn, batch_id: str, status: str = None) -> dict:
    """Compute live counts and update download_batches in SQLite in real time."""
    counts = batch_counts(conn, batch_id)
    if status:
        conn.execute(
            """UPDATE download_batches
               SET total_links=?, total_success=?, total_failed=?,
                   total_images=?, total_videos=?, total_pages=?,
                   total_documents=?, total_other=?, status=?
               WHERE id=?""",
            (counts["total_links"], counts["total_success"], counts["total_failed"],
             counts["total_images"], counts["total_videos"], counts["total_pages"],
             counts["total_documents"], counts["total_other"], status, batch_id),
        )
    else:
        conn.execute(
            """UPDATE download_batches
               SET total_links=?, total_success=?, total_failed=?,
                   total_images=?, total_videos=?, total_pages=?,
                   total_documents=?, total_other=?
               WHERE id=?""",
            (counts["total_links"], counts["total_success"], counts["total_failed"],
             counts["total_images"], counts["total_videos"], counts["total_pages"],
             counts["total_documents"], counts["total_other"], batch_id),
        )
    conn.commit()
    return counts


# A batch is finished only when every thread working on it has ended: the main
# batch thread plus any file the user resumed while it was still running.
BATCH_RUNNERS = {}
_runner_lock = threading.Lock()


def _runner_start(batch_id: str):
    with _runner_lock:
        BATCH_RUNNERS[batch_id] = BATCH_RUNNERS.get(batch_id, 0) + 1


def _runner_try_join(batch_id: str) -> bool:
    """Count one more thread on a batch - only while the batch is still running."""
    with _runner_lock:
        if batch_id not in BATCH_RUNNERS:
            return False
        BATCH_RUNNERS[batch_id] += 1
        return True


def _runner_finish(batch_id: str):
    with _runner_lock:
        left = BATCH_RUNNERS.get(batch_id, 1) - 1
        if left > 0:
            BATCH_RUNNERS[batch_id] = left
            return
        BATCH_RUNNERS.pop(batch_id, None)
    conn = get_db()
    sync_batch_counts(conn, batch_id,
                      status='cancelled' if is_batch_cancelled(batch_id) else 'completed')
    conn.close()
    with _cancel_lock:
        ACTIVE_BATCH_CANCELS.pop(batch_id, None)


def _insert_batch_items(conn, batch_id: str, items: list, opts: dict) -> list:
    """Add links to a batch as 'pending' rows. Returns [{id, url, type_hint}] in order."""
    item_ids = []
    for item in items:
        url = item["url"]
        type_hint = item.get("type_hint", "auto")
        det = detect_url_type(url)
        route = resolve_route(url, type_hint, opts["link_mode"])
        if type_hint == "audio":
            initial_type = "audio"
        elif det != "unknown":
            initial_type = det
        elif route == "page":
            initial_type = "page"
        elif route == "video":
            initial_type = "video"
        elif route == "direct":
            initial_type = classify_url(url)
            if initial_type == "unknown":
                initial_type = type_hint if type_hint in ("image", "video") else "file"
        else:
            initial_type = type_hint if type_hint in ("image", "video") else None

        meta = {"quality": "audio" if type_hint == "audio" else opts["video_quality"]}
        cur = conn.execute(
            "INSERT INTO download_items (batch_id, url, file_type, route, meta) VALUES (?, ?, ?, ?, ?)",
            (batch_id, url, initial_type, route, json.dumps(meta)),
        )
        item_ids.append({"id": cur.lastrowid, "url": url, "type_hint": type_hint})
    conn.commit()
    return item_ids


# ---------------------------------------------------------------------------
# Playlists: one row per video
# ---------------------------------------------------------------------------

MAX_PLAYLIST_ITEMS = max(1, int(os.environ.get("BULK_GRAB_MAX_PLAYLIST", "500")))   # safety limit per link

# Links that are clearly ONE video: no need to look for a playlist behind them.
_SINGLE_VIDEO_RES = [re.compile(p, re.I) for p in (
    r"youtube\.com/watch\?(?:[^#]*&)?v=[\w-]{11}",
    r"youtu\.be/[\w-]{11}",
    r"youtube(?:-nocookie)?\.com/(?:shorts|live|embed|v)/(?!videoseries)[\w-]{11}",
    r"vimeo\.com/(?:video/)?\d+(?:$|[/?#])",
    r"dailymotion\.com/video/",
    r"tiktok\.com/.+/video/",
    r"(?:twitter|x)\.com/.+/status/",
    r"instagram\.com/(?:p|reel|reels|tv)/",
    r"facebook\.com/(?:watch/?\?v=|reel/|[^/]+/videos/)",
    r"reddit\.com/r/[^/]+/comments/",
    r"twitch\.tv/videos/\d+|clips\.twitch\.tv/|twitch\.tv/[^/]+/clip/",
    r"bilibili\.com/video/",
    r"soundcloud\.com/[^/]+/(?!sets/|likes|reposts|tracks|albums|popular)[^/?#]+(?:$|[?#])",
)]


def _is_single_video_url(url: str) -> bool:
    return any(r.search(url) for r in _SINGLE_VIDEO_RES)


def _entry_url(e: dict):
    """Address of one playlist entry from yt-dlp's flat listing."""
    u = e.get("webpage_url") or e.get("url") or ""
    if u.startswith(("http://", "https://")):
        return u
    vid = e.get("id") or u
    if vid and str(e.get("ie_key", "")).lower().startswith("youtube"):
        return f"https://www.youtube.com/watch?v={vid}"
    return None


def _is_nested_listing(e: dict) -> bool:
    """An entry that is itself a playlist (a channel's Videos / Shorts tabs ...)."""
    return e.get("_type") == "playlist" or bool(
        re.search(r"(Tab|Playlist|Channel|User|Album|Set|Showcase|Series)$", str(e.get("ie_key") or "")))


def list_playlist(url: str, limit: int = None):
    """
    Read a link WITHOUT downloading it. Returns (title, [(video_url, title)], truncated)
    when it is a playlist / channel / album, or None when it is a single video.
    """
    import yt_dlp
    limit = limit or MAX_PLAYLIST_ITEMS
    ydl_opts = {
        "quiet": True, "no_warnings": True, "skip_download": True,
        "extract_flat": "in_playlist",     # list the videos only; do not open each one
        "noplaylist": True,                # a video link with &list=... stays one video
        "playlistend": limit,
        "socket_timeout": 30, "retries": 3,
    }
    proxy = get_settings().get("proxy")
    if proxy:
        ydl_opts["proxy"] = proxy

    seen, out = set(), []

    def walk(link: str, depth: int):
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(link, download=False)
        if not info or info.get("_type") not in ("playlist", "multi_video"):
            return None
        for e in info.get("entries") or []:
            if len(out) >= limit:
                break
            if not e:
                continue
            eurl = _entry_url(e)
            if not eurl or eurl in seen:
                continue
            seen.add(eurl)
            if _is_nested_listing(e) and depth < 2:
                walk(eurl, depth + 1)
            elif not _is_nested_listing(e):
                out.append((eurl, e.get("title") or ""))
        return info.get("title") or info.get("id") or ""

    title = walk(url, 0)
    if title is None:
        return None
    return title, out, len(out) >= limit


def download_video_or_playlist(url: str, dest: Path, item_id: int, batch_id: str, opts: dict, root: Path):
    """
    A video-site link: one video is downloaded as before. A playlist / channel is first
    read, then every video in it becomes its own row (own progress, pause / stop, Save)
    and is downloaded into a folder named after the playlist, numbered in playlist order.
    """
    quality = opts["video_quality"]
    if _is_single_video_url(url):
        return download_video(url, dest, item_id, batch_id, quality, root=root)

    listing = None
    try:
        listing = list_playlist(url)
    except Exception as e:      # could not read it as a playlist: treat it as one video
        print(f"  [playlist] {url}: {str(e)[:160]}")
    if listing is None:
        return download_video(url, dest, item_id, batch_id, quality, root=root)

    title, entries, truncated = listing
    conn = get_db()
    try:
        reason = _interrupt_reason(batch_id, item_id)
        if reason:
            _settle_interrupt(conn, item_id, reason)
            return
        if not entries:
            _fail_item(conn, item_id, "The playlist is empty or none of its videos can be listed")
            return

        folder = _fresh_dir(dest, re.sub(r"[\s_]+", "_", sanitize_filename(title or "playlist")).strip("_")[:80]
                            or "playlist")
        width = max(2, len(str(len(entries))))
        tasks = []
        for n, (eurl, _etitle) in enumerate(entries, 1):
            cur = conn.execute(
                "INSERT INTO download_items (batch_id, url, page_url, file_type) VALUES (?, ?, ?, 'video')",
                (batch_id, eurl, url))
            tasks.append((cur.lastrowid, eurl, f"{n:0{width}d} - "))
        note = f"Playlist \"{title}\": {len(entries)} videos added below"
        if truncated:
            note += f" (limit of {MAX_PLAYLIST_ITEMS} reached - set BULK_GRAB_MAX_PLAYLIST to raise it)"
        # this row now only stands for the playlist; every video has its own row
        conn.execute(
            """UPDATE download_items
               SET status='completed', file_type='page', file_name=?, file_size=0,
                   error_message=?, downloaded_at=?, bytes_done=0, bytes_total=0, speed_bps=0
               WHERE id=?""",
            (_label(folder, root) + "/", note, datetime.utcnow().isoformat(), item_id))
        conn.commit()
        sync_batch_counts(conn, batch_id)
    finally:
        conn.close()

    def run_entry(pair):
        (iid, eurl, prefix), ticket = pair
        try:
            if is_batch_cancelled(batch_id) or not is_server_running():
                return
            _TL.ticket = ticket          # this video's place in the download queue
            download_video(eurl, folder, iid, batch_id, quality, root=root, name_prefix=prefix)
        except Exception as e:           # download_video handles its own errors; last resort
            c = get_db()
            _fail_item(c, iid, str(e))
            c.close()
        finally:
            _TL.ticket = None
            FILE_GATE.discard(ticket)
            c = get_db()
            sync_batch_counts(c, batch_id)
            c.close()

    pairs = [(t, FILE_GATE.ticket()) for t in tasks]      # queue places are taken in playlist order
    with ThreadPoolExecutor(max_workers=WORKER_THREADS) as pool:
        list(pool.map(run_entry, pairs))


def _run_links(batch_id: str, item_ids: list, dest: Path, opts: dict):
    """Work through links in order, at most 'downloads at a time' together.
    The caller must have called _runner_start(batch_id) once for this call."""
    def worker(arg):
        item_info, ticket = arg
        url, iid = item_info["url"], item_info["id"]
        got = False
        try:
            got = LINK_GATE.wait(
                ticket, abort=lambda: is_batch_cancelled(batch_id) or not is_server_running(),
                force=lambda: is_forced(iid))
            if is_batch_cancelled(batch_id) or not is_server_running():
                c = get_db()
                c.execute("UPDATE download_items SET status='failed', error_message='Cancelled by user or server stopped', downloaded_at=? WHERE id=?",
                          (datetime.utcnow().isoformat(), iid))
                sync_batch_counts(c, batch_id)
                c.close()
                return

            route = resolve_route(url, item_info["type_hint"], opts["link_mode"])
            try:
                if route == "page":
                    # a page is being scanned; files and videos mark themselves 'downloading'
                    # once they get a free slot, until then they show as Queued
                    c = get_db()
                    c.execute("UPDATE download_items SET status='downloading' WHERE id=?", (iid,))
                    c.commit()
                    sync_batch_counts(c, batch_id)
                    c.close()
                    process_page(batch_id, iid, url, dest, opts)
                elif route == "video":
                    v_opts = dict(opts, video_quality="audio") if item_info["type_hint"] == "audio" else opts
                    download_video_or_playlist(url, dest, iid, batch_id, v_opts, root=dest)
                else:
                    download_file(url, dest, iid, batch_id, root=dest)
            except Exception as e:
                c = get_db()
                c.execute("UPDATE download_items SET status='failed', error_message=?, downloaded_at=? WHERE id=?",
                          (str(e)[:500], datetime.utcnow().isoformat(), iid))
                c.commit()
                c.close()
            finally:
                c = get_db()
                sync_batch_counts(c, batch_id)
                c.close()
        finally:
            unforce_item(iid)
            if got:
                LINK_GATE.release()
            LINK_GATE.discard(ticket)

    try:
        # places in the queue are taken now, in link order
        pairs = [(info, LINK_GATE.ticket()) for info in item_ids]
        with ThreadPoolExecutor(max_workers=WORKER_THREADS) as pool:
            list(pool.map(worker, pairs))
    finally:
        _runner_finish(batch_id)


def process_batch(batch_id: str, items: list, folder_path: str, options: dict = None):
    """
    Process all URLs in a batch.
    items: list of dicts with 'url', 'type_hint' (auto/image/video/page)
    options: see normalize_options()
    The caller must have called _runner_start(batch_id) before starting this thread.
    """
    opts = normalize_options(options)
    dest = Path(folder_path)
    try:
        conn = get_db()
        item_ids = _insert_batch_items(conn, batch_id, items, opts)
        conn.execute("UPDATE download_batches SET status='downloading' WHERE id=?", (batch_id,))
        sync_batch_counts(conn, batch_id, status='downloading')
        conn.close()
    except Exception:
        _runner_finish(batch_id)
        raise
    _run_links(batch_id, item_ids, dest, opts)


def add_to_running_batch(batch_id: str, items: list, options: dict = None):
    """
    Put more links at the end of the queue of a batch that is still running.
    Returns {"added": n, "skipped": m}, or None when the batch is not running (any more).
    Links already in the batch are skipped.
    """
    if not _runner_try_join(batch_id):
        return None
    try:
        opts = normalize_options(options)
        conn = get_db()
        have = {r["url"] for r in conn.execute(
            "SELECT url FROM download_items WHERE batch_id=? AND page_url IS NULL", (batch_id,))}
        fresh = [i for i in items if i["url"] not in have]
        skipped = len(items) - len(fresh)
        folder = conn.execute("SELECT folder_path FROM download_batches WHERE id=?",
                              (batch_id,)).fetchone()["folder_path"]
        if not fresh:
            conn.close()
            _runner_finish(batch_id)
            return {"added": 0, "skipped": skipped}
        item_ids = _insert_batch_items(conn, batch_id, fresh, opts)
        sync_batch_counts(conn, batch_id)       # total goes up straight away
        conn.close()
    except Exception:
        _runner_finish(batch_id)
        raise
    threading.Thread(target=_run_links, args=(batch_id, item_ids, Path(folder), opts),
                     daemon=True).start()
    return {"added": len(fresh), "skipped": skipped}


# ---------------------------------------------------------------------------
# Saving straight to the person's device (nothing is stored on the server)
#
# Everybody who is not on the server machine itself (all visitors on Railway, other computers
# on the network) gets NO copy on the server. When a file is saved, the server opens the
# source and passes the bytes on to that person's browser while they arrive, so the browser
# writes the file into the Downloads folder of the person's own device. SQLite only keeps the
# history (links, names, sizes, status). Link types:
#   direct   - a plain file: relayed 1:1 (with Range support, so the browser can resume it)
#   video    - a video-site link: yt-dlp finds the stream, ffmpeg joins video + audio on the fly
#   page     - a web page: scanned in memory; the files found inside are sent as ONE streamed ZIP
#   playlist - row standing for a playlist; every video has its own 'video' row
#   asset    - a file found inside a page (saved through the page's ZIP)
# ---------------------------------------------------------------------------

DEVICE_LABEL = "This device"
STREAM_GATE_WAIT = 120            # seconds a save may wait for a free slot
ZIP_PREFETCH = 4                  # small files fetched ahead in parallel while a ZIP is built
ZIP_SMALL_BYTES = 4 * 1024 * 1024
PAGE_CACHE_MAX = 40
PAGE_CACHE_TTL = 3600
PAGE_CACHE_PREFETCH_BYTES = 16 * 1024 * 1024
IDLE_BATCH_SECONDS = 30 * 60      # a batch nobody polls for this long is closed
INTERRUPTED_MSG = ("Interrupted before the whole file reached your device (cancelled in the browser "
                   "or the connection dropped) - click Retry")

ACTIVE_STREAMS = {}               # token -> batch_id : files / ZIPs being sent right now
_STREAM_ITEMS = set()             # item ids being sent right now
_streams_lock = threading.Lock()
LAST_TOUCH = {}                   # batch_id -> last time the page asked for its status
PREPARING = {}                    # batch_id -> number of link-preparing jobs still running
_prep_lock = threading.Lock()


def _is_device_batch(batch) -> bool:
    try:
        return batch is not None and batch["folder_path"] == DEVICE_LABEL
    except (KeyError, IndexError, TypeError):
        return False


def _touch(batch_id: str) -> None:
    LAST_TOUCH[batch_id] = time.time()


def _claim_item(item_id: int) -> bool:
    with _streams_lock:
        if item_id in _STREAM_ITEMS:
            return False
        _STREAM_ITEMS.add(item_id)
        return True


def _release_item(item_id: int) -> None:
    with _streams_lock:
        _STREAM_ITEMS.discard(item_id)


def _stream_begin(batch_id: str):
    token = object()
    with _streams_lock:
        ACTIVE_STREAMS[token] = batch_id
    return token


def _stream_end(token) -> None:
    with _streams_lock:
        ACTIVE_STREAMS.pop(token, None)


def _streams_in_batch(batch_id: str) -> int:
    with _streams_lock:
        return sum(1 for b in ACTIVE_STREAMS.values() if b == batch_id)


def _meta(row) -> dict:
    try:
        m = json.loads(row["meta"] or "{}")
        return m if isinstance(m, dict) else {}
    except (ValueError, TypeError, KeyError, IndexError):
        return {}


def _update_item(conn, item_id: int, **cols) -> None:
    """UPDATE download_items SET <cols> (column names come from code, never from a visitor)."""
    if not cols:
        return
    sets = ", ".join(f"{k}=?" for k in cols)
    try:
        conn.execute(f"UPDATE download_items SET {sets} WHERE id=?", list(cols.values()) + [item_id])
        conn.commit()
    except sqlite3.Error:
        pass


def _now() -> str:
    return datetime.utcnow().isoformat()


def _dev_err(e: Exception, done: int = 0) -> str:
    """Error text for a file that goes to the device (Retry instead of Resume)."""
    status = http_status_of(e)
    if status == 404 or status == 410:
        return f"The file was not found on the site ({status})"
    if status in (401, 403):
        return f"The site refused access ({status}) - the file may need a login or cookies"
    return _friendly_error(e, done).replace("click Resume", "click Retry")


# ---- naming ---------------------------------------------------------------

def _file_name_for(url, ctype, disposition, item_id, kind=None, prefix="") -> str:
    name = ""
    if disposition:
        try:
            _v, params = parse_options_header(disposition)
            name = params.get("filename") or ""
        except Exception:
            name = ""
    if name:
        try:                       # raw UTF-8 bytes in the header arrive as latin-1 text
            name = name.encode("latin-1").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
        name = sanitize_filename(Path(name.replace("\\", "/")).name)
    if not name or name == "download":
        name = sanitize_filename(Path(unquote(urlparse(url).path)).name)
    if not name or name == "download":
        name = f"file_{item_id}" if item_id else "file"
    if not Path(name).suffix:
        name += guess_extension(ctype, url, kind)
    return prefix + name


def _file_type_for(url, ctype, kind=None) -> str:
    if kind:
        return KIND_FILE_TYPE.get(kind, kind)
    ext = guess_extension(ctype, url, kind)
    ct = (ctype or "").lower()
    if ext in IMAGE_EXTENSIONS or "image" in ct:
        return "image"
    if ext in VIDEO_EXTENSIONS or "video" in ct:
        return "video"
    t = classify_url(url)
    return "file" if t == "unknown" else t


def _disposition(name: str) -> str:
    ascii_name = re.sub(r"[^\x20-\x7e]", "_", name).replace('"', "'").replace("\\", "_")
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name, safe='')}"


# ---- fetching -------------------------------------------------------------

_REDIRECT_CODES = (301, 302, 303, 307, 308)


def _upstream_get(url: str, headers: dict, timeout=(15, REQUEST_TIMEOUT)):
    """GET that follows redirects by hand, so that every hop is checked: no link (and no
    redirect) may lead to this server itself or to a private network."""
    for _ in range(8):
        check_public_url(url, force=True)
        resp = HTTP.get(url, headers=headers, stream=True, timeout=timeout, allow_redirects=False)
        loc = resp.headers.get("Location")
        if resp.status_code in _REDIRECT_CODES and loc:
            url = urljoin(resp.url, loc)
            resp.close()
            continue
        return resp
    raise Exception("Too many redirects")


class RangeUnsatisfiable(Exception):
    def __init__(self, total):
        super().__init__("Requested range not satisfiable")
        self.total = total


class Source:
    """Where the bytes of one file come from."""
    filename = "download"
    content_type = "application/octet-stream"
    file_type = None
    length = None          # bytes this response will carry (None = unknown)
    total = None           # size of the whole file (None = unknown)
    est_total = 0          # a guess used only for the progress bar
    start = 0              # first byte served (non-zero when the browser resumes a download)
    status = 200
    can_resume = False     # may be re-opened at a later byte after a dropped connection
    etag = None
    last_modified = None

    def chunks(self):
        raise NotImplementedError

    def reopen(self, pos: int):
        raise Exception("This file cannot be continued after the connection dropped")

    def close(self):
        pass


class BytesSource(Source):
    def __init__(self, data: bytes, content_type: str, filename: str, file_type: str = None):
        self.data = data
        self.content_type = content_type or "application/octet-stream"
        self.filename = filename
        self.file_type = file_type
        self.length = self.total = len(data)

    def chunks(self):
        for i in range(0, len(self.data), CHUNK_SIZE):
            yield self.data[i:i + CHUNK_SIZE]


class HttpSource(Source):
    def __init__(self, resp, params, **kw):
        self.resp = resp
        self.params = params
        self.pos = kw["start"]
        self.start = kw["start"]
        self.status = kw["status"]
        self.length = kw["length"]
        self.total = kw["total"]
        self.validator = kw["validator"]
        self.can_resume = kw["ranged"]
        self.etag = kw["etag"]
        self.last_modified = kw["last_modified"]
        self.filename = kw["filename"]
        self.content_type = kw["content_type"]
        self.file_type = kw["file_type"]

    def chunks(self):
        for chunk in self.resp.iter_content(CHUNK_SIZE):
            if chunk:
                self.pos += len(chunk)
                yield chunk
        if self.total is not None and self.pos < self.total:
            raise requests.exceptions.ChunkedEncodingError("Connection closed before the whole file arrived")

    def reopen(self, pos: int):
        try:
            self.resp.close()
        except Exception:
            pass
        new = open_http(**dict(self.params, start=pos, if_range=self.validator))
        if not isinstance(new, HttpSource) or new.status != 206 or new.start != pos:
            new.close()
            raise Exception("The site cannot continue this file after a dropped connection")
        self.resp, new.resp = new.resp, None
        self.pos = pos

    def close(self):
        try:
            if self.resp is not None:
                self.resp.close()
        except Exception:
            pass


def open_http(url, *, headers=None, referer=None, kind=None, start=0, if_range=None,
              item_id=0, prefix="", browser_fallback=False):
    """Open a file on a web server. `start` > 0 asks for the rest of the file (Range)."""
    params = dict(url=url, headers=headers, referer=referer, kind=kind, item_id=item_id,
                  prefix=prefix, browser_fallback=browser_fallback)
    refresh_site = False
    html_tries = 0
    while True:
        h = dict(headers) if headers is not None else _headers(referer)
        h["Accept-Encoding"] = "identity"            # exact byte counts, safe to resume
        if headers is None:
            h.update(site_headers(url, refresh=refresh_site))   # e.g. gofile login cookie
        refresh_site = False
        if start > 0:
            h["Range"] = f"bytes={start}-"
            if if_range:
                h["If-Range"] = if_range
        resp = _upstream_get(url, h)
        if browser_fallback and start == 0 and _is_blocked(resp):
            got = _browser_fetch(url, referer)        # refused (e.g. Cloudflare): ask the real browser
            if got is not None:
                resp.close()
                body, ctype = got
                return BytesSource(body, ctype, _file_name_for(url, ctype, None, item_id, kind, prefix),
                                   _file_type_for(url, ctype, kind))
        if resp.status_code == 416:
            m = re.match(r"\s*bytes\s+\*/(\d+)", resp.headers.get("Content-Range", ""))
            resp.close()
            raise RangeUnsatisfiable(int(m.group(1)) if m else None)
        try:
            resp.raise_for_status()
        except Exception:
            resp.close()
            raise
        ctype = resp.headers.get("Content-Type", "")
        if kind is None and start == 0 and _is_web_page_for_file(url, ctype):
            # a login / "click to download" page, not the file: never hand it over as a video
            resp.close()
            html_tries += 1
            if html_tries == 1:
                refresh_site = True
                if not referer and headers is None:
                    p = urlparse(url)
                    referer = f"{p.scheme}://{p.netloc}/"
                continue
            raise Exception("The server sent a web page instead of the file. The link probably needs a login "
                            "or cookies (set BULK_GRAB_COOKIES), or it is not a direct link.")
        break

    cl = resp.headers.get("Content-Length")
    cl = int(cl) if cl and cl.isdigit() else None
    encoded = resp.headers.get("Content-Encoding", "identity").lower() != "identity"
    resumed = start > 0 and resp.status_code == 206
    if resumed:
        m = re.match(r"\s*bytes\s+(\d+)-(\d+)/(\d+|\*)", resp.headers.get("Content-Range", ""))
        if not m or int(m.group(1)) != start:
            resp.close()
            raise Exception("The site did not continue at the right place")
        total = int(m.group(3)) if m.group(3).isdigit() else None
        length = cl if cl is not None else (total - start if total else None)
        begin = start
    else:
        begin = 0
        length = total = cl
    if encoded:
        length = total = None
    etag = resp.headers.get("ETag")
    strong = etag if etag and not etag.startswith("W/") else None
    ranged = (not encoded) and total is not None and (
        resp.status_code == 206 or "bytes" in resp.headers.get("Accept-Ranges", "").lower())
    return HttpSource(
        resp, params, start=begin, status=206 if resumed else 200, length=length, total=total,
        validator=strong or resp.headers.get("Last-Modified"), ranged=ranged, etag=strong,
        last_modified=resp.headers.get("Last-Modified"),
        filename=_file_name_for(url, ctype, resp.headers.get("Content-Disposition"), item_id, kind, prefix),
        content_type=ctype or "application/octet-stream", file_type=_file_type_for(url, ctype, kind))


def iter_source(src, conn, item_id, batch_id, auto):
    """Yield the bytes of src. When the connection to the source drops, wait for it and continue
    from the last byte (Range) - the person's download just pauses for a moment."""
    fails = 0
    mark = src.start
    it = src.chunks()
    while True:
        _raise_if_interrupted(batch_id, item_id)
        try:
            chunk = next(it)
        except StopIteration:
            return
        except DownloadCancelled:
            raise
        except Exception as e:
            _raise_if_interrupted(batch_id, item_id)
            status = http_status_of(e)
            if status is not None and (status in RETRY_STATUS or status >= 500):
                reason = f"Server error {status}"
            elif is_network_error(e):
                reason = "Connection lost"
            else:
                raise
            if not (auto and src.can_resume):
                raise
            cur = getattr(src, "pos", src.start)
            if cur > mark:
                fails, mark = 0, cur
            if fails >= MAX_SERVER_ERROR_RETRIES + 3:
                raise
            wait_before_retry(conn, item_id, batch_id, fails, reason)
            fails += 1
            src.reopen(cur)
            it = src.chunks()
            continue
        yield chunk


# ---- video sites (yt-dlp finds the stream, ffmpeg joins it) ----------------

def _quality_format(quality: str) -> str:
    if quality == "720p":
        return "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/best[height<=720]"
    if quality == "480p":
        return "bestvideo[height<=480][ext=mp4]+bestaudio[ext=m4a]/best[height<=480]"
    if quality == "audio":
        return "bestaudio[ext=m4a]/bestaudio"
    return "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best"


def _plan_video(url: str, quality: str) -> dict:
    """Ask yt-dlp where the video's streams are (nothing is downloaded)."""
    import yt_dlp
    check_public_url(url, force=True)
    opts = {"format": _quality_format(quality), "noplaylist": True, "quiet": True, "no_warnings": True,
            "skip_download": True, "socket_timeout": 30, "retries": 3}
    proxy = get_settings().get("proxy")
    if proxy:
        opts["proxy"] = proxy
    extra = site_headers(url)
    if extra:
        opts["http_headers"] = extra
    if COOKIES_FILE.is_file():
        opts["cookiefile"] = str(COOKIES_FILE)
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
        if not info:
            raise Exception("yt-dlp could not read this video")
        inputs = []
        for f in (info.get("requested_formats") or [info]):
            furl = f.get("url")
            if not furl:
                raise Exception("yt-dlp found no stream for this video")
            headers = dict(f.get("http_headers") or info.get("http_headers") or {})
            try:
                cookie = ydl.cookiejar.get_cookie_header(furl)
            except Exception:
                cookie = ""
            if cookie:
                headers["Cookie"] = cookie
            inputs.append({
                "url": furl, "headers": headers, "protocol": str(f.get("protocol") or ""),
                "fragments": bool(f.get("fragments")), "ext": f.get("ext") or "",
                "has_video": (f.get("vcodec") or "none") != "none",
                "size": f.get("filesize") or f.get("filesize_approx") or 0,
            })
    return {"title": (info.get("title") or "").strip(), "ext": info.get("ext") or "mp4", "inputs": inputs}


class ProcSource(Source):
    """Bytes produced by an ffmpeg process (joining video + audio, making MP3)."""

    def __init__(self, cmd, env, filename, content_type, file_type, est_total=0):
        self.filename, self.content_type, self.file_type = filename, content_type, file_type
        self.est_total = est_total
        self._err = collections.deque(maxlen=30)
        self._first = None
        self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, bufsize=0, env=env)
        threading.Thread(target=self._drain, daemon=True).start()

    def _drain(self):
        try:
            for line in iter(self.proc.stderr.readline, b""):
                self._err.append(line.decode("utf-8", "replace").rstrip())
        except Exception:
            pass

    def _explain(self) -> str:
        tail = " | ".join(l for l in list(self._err)[-3:] if l)
        return ("Could not read the video stream" + (f" ({tail[:300]})" if tail else ""))

    def prime(self):
        """Wait for the first bytes, so that a failure becomes a clear error message."""
        if self._first is None:
            self._first = self.proc.stdout.read(CHUNK_SIZE)
            if not self._first:
                self.close()
                raise Exception(self._explain())

    def chunks(self):
        try:
            first, self._first = self._first, None
            if first:
                yield first
            while True:
                data = self.proc.stdout.read(CHUNK_SIZE)
                if not data:
                    break
                yield data
            if self.proc.wait(timeout=15) != 0:
                raise Exception(self._explain())
        finally:
            self.close()

    def close(self):
        try:
            if self.proc.poll() is None:
                self.proc.kill()
            self.proc.stdout.close()
            self.proc.stderr.close()
            self.proc.wait(timeout=5)
        except Exception:
            pass


def _ffmpeg_source(inputs, mode: str, name: str) -> ProcSource:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise Exception("ffmpeg is not installed on the server")
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin"]
    for i in inputs:
        check_public_url(i["url"], force=True)
        hdr = "".join(f"{k}: {v}\r\n" for k, v in i["headers"].items()
                      if k.lower() not in ("accept-encoding", "range") and "\n" not in str(v) and "\r" not in str(v))
        # only http(s): a crafted playlist must not make ffmpeg read files of the server
        cmd += ["-protocol_whitelist", "http,https,tcp,tls,crypto", "-rw_timeout", "30000000"]
        if hdr:
            cmd += ["-headers", hdr]
        cmd += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5", "-i", i["url"]]
    if mode == "mp3":
        cmd += ["-vn", "-c:a", "libmp3lame", "-q:a", "2", "-f", "mp3", "pipe:1"]
        ctype, ftype = "audio/mpeg", "audio"
    else:
        if len(inputs) == 2:
            vi = next((n for n, i in enumerate(inputs) if i["has_video"]), 0)
            cmd += ["-map", f"{vi}:v:0", "-map", f"{1 - vi}:a:0"]
        # fragmented MP4: can be written while it is being made, plays everywhere
        cmd += ["-c", "copy", "-movflags", "frag_keyframe+empty_moov+default_base_moof", "-f", "mp4", "pipe:1"]
        ctype, ftype = "video/mp4", "video"
    env = dict(os.environ)
    proxy = get_settings().get("proxy") or ""
    if proxy.startswith("http"):
        env["http_proxy"] = env["https_proxy"] = proxy
    src = ProcSource(cmd, env, name, ctype, ftype, est_total=sum(i["size"] for i in inputs))
    src.prime()
    return src


def open_video(url, quality, *, prefix="", start=0, if_range=None, item_id=0):
    plan = _plan_video(url, quality)
    title = sanitize_filename(plan["title"] or f"video_{item_id}")
    inputs = plan["inputs"]
    first = inputs[0]
    if quality == "audio":
        return _ffmpeg_source([first], "mp3", f"{prefix}{title}.mp3")
    if len(inputs) == 1 and first["protocol"] in ("http", "https") and not first["fragments"]:
        src = open_http(first["url"], headers=first["headers"], start=start, if_range=if_range,
                        item_id=item_id, kind="video")
        src.filename = f"{prefix}{title}.{first['ext'] or plan['ext'] or 'mp4'}"
        src.file_type = "video"
        return src
    if any(i["fragments"] and "m3u8" not in i["protocol"] for i in inputs):
        raise Exception("This video uses a streaming format that cannot be sent directly - "
                        "try another video quality")
    return _ffmpeg_source(inputs, "mux", f"{prefix}{title}.mp4")


def open_item_source(row, start=0, if_range=None, prefetched=None):
    """The Source for one history row (a link, a video or a file found in a page)."""
    meta = _meta(row)
    url, item_id, prefix = row["url"], row["id"], meta.get("prefix", "")
    if row["route"] == "video" or meta.get("kind") in ("embed", "stream"):
        return open_video(url, meta.get("quality", "best"), prefix=prefix, start=start,
                          if_range=if_range, item_id=item_id)
    if prefetched is not None:
        body, ctype = prefetched
        return BytesSource(body, ctype, _file_name_for(url, ctype, None, item_id, meta.get("kind"), prefix),
                           _file_type_for(url, ctype, meta.get("kind")))
    return open_http(url, referer=meta.get("referer"), kind=meta.get("kind"), start=start, if_range=if_range,
                     item_id=item_id, prefix=prefix, browser_fallback=bool(meta.get("bf")))


# ---- response bodies ------------------------------------------------------

class _Relay:
    """A WSGI response body that is always cleaned up, even when the browser never starts reading."""

    def __init__(self, gen, finish):
        self._gen, self._finish, self._closed = gen, finish, False

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._gen)

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            self._gen.close()
        finally:
            self._finish()


def _settle_batch(batch_id: str) -> None:
    c = get_db()
    try:
        sync_batch_counts(c, batch_id)
    finally:
        c.close()
    _maybe_finish_remote_batch(batch_id)


def _cancel_message(mode: str):
    """(status, text) for a file that was interrupted on purpose."""
    if mode in ("stop", "pause"):
        return "stopped", INTERRUPT_MESSAGES["stop"]
    return "failed", INTERRUPT_MESSAGES["cancel"]


class _SaveJob:
    """One file on its way to a browser."""

    def __init__(self, row, src, batch_id, token):
        self.row, self.src, self.token = row, src, token
        self.item_id, self.batch_id = row["id"], batch_id
        self.sent = 0
        self.started = False
        self.finished = False

    def body(self):
        src, iid, bid = self.src, self.item_id, self.batch_id
        conn = get_db()
        try:
            auto = auto_resume_enabled(bid)
            meter = SpeedMeter(src.start)
            est = src.total or (src.start + src.length if src.length is not None else 0) or src.est_total or 0
            last = 0.0
            for chunk in iter_source(src, conn, iid, bid, auto):
                self.started = True
                self.sent += len(chunk)
                yield chunk
                now = time.time()
                if now - last >= PROGRESS_INTERVAL:
                    last = now
                    done = src.start + self.sent
                    _save_progress(conn, iid, done, max(est, done) if est else 0, meter.update(done))
                    _touch(bid)
            done = src.start + self.sent
            self.finished = True
            _update_item(conn, iid, status="completed", file_name=src.filename, file_type=src.file_type,
                         file_size=src.total or done, downloaded_at=_now(), bytes_done=done,
                         bytes_total=src.total or done, error_message=None, speed_bps=0)
        except DownloadCancelled as e:
            self.finished = True
            status, text = _cancel_message(e.mode)
            pop_item_control(iid)
            _update_item(conn, iid, status=status, error_message=text, downloaded_at=_now(), speed_bps=0)
            raise
        except GeneratorExit:
            self.finished = True
            _update_item(conn, iid, status="failed", error_message=INTERRUPTED_MSG, downloaded_at=_now(),
                         speed_bps=0)
            raise
        except Exception as e:
            self.finished = True
            _update_item(conn, iid, status="failed", error_message=_dev_err(e, self.sent),
                         downloaded_at=_now(), speed_bps=0)
            raise
        finally:
            conn.close()

    def finish(self):
        try:
            self.src.close()
        except Exception:
            pass
        if not self.finished:
            c = get_db()
            try:       # never started: back to 'pending'; started and dropped: failed
                if self.started:
                    _update_item(c, self.item_id, status="failed", error_message=INTERRUPTED_MSG,
                                 downloaded_at=_now(), speed_bps=0)
                else:
                    _update_item(c, self.item_id, status="pending", error_message=None, speed_bps=0)
            finally:
                c.close()
        FILE_GATE.release()
        _stream_end(self.token)
        _release_item(self.item_id)
        _settle_batch(self.batch_id)


def _reopen_batch(batch_id: str) -> None:
    """A file of a finished batch is saved again (Retry): the batch is active again until it ends."""
    conn = get_db()
    try:
        row = conn.execute("SELECT status FROM download_batches WHERE id=?", (batch_id,)).fetchone()
        if row and row["status"] == "completed":
            conn.execute("UPDATE download_batches SET status='downloading' WHERE id=?", (batch_id,))
            conn.commit()
    finally:
        conn.close()
    with _cancel_lock:
        ACTIVE_BATCH_CANCELS.setdefault(batch_id, threading.Event())
    _touch(batch_id)


def _wait_for_slot(batch_id: str) -> bool:
    t0 = time.time()
    ticket = FILE_GATE.ticket()
    return FILE_GATE.wait(ticket, abort=lambda: (time.time() - t0 > STREAM_GATE_WAIT
                                                 or is_batch_cancelled(batch_id) or not is_server_running()))


def _parse_range_start(header):
    m = re.fullmatch(r"\s*bytes=(\d+)-\s*", header or "")
    return int(m.group(1)) if m else 0


def save_one_item(row, batch):
    """Response that sends one file to the browser (called by /api/item/<id>/save)."""
    iid, bid = row["id"], row["batch_id"]
    if not _claim_item(iid):
        return jsonify({"error": "This file is already being saved"}), 409
    start = _parse_range_start(request.headers.get("Range"))
    if_range = request.headers.get("If-Range")
    if not _wait_for_slot(bid):
        _release_item(iid)
        return jsonify({"error": "The server is busy - try again in a moment"}), 503
    token = None
    try:
        _reopen_batch(bid)
        src = open_item_source(row, start, if_range)
    except RangeUnsatisfiable as e:
        FILE_GATE.release()
        _release_item(iid)
        resp = Response(status=416)
        if e.total is not None:
            resp.headers["Content-Range"] = f"bytes */{e.total}"
        return resp
    except Exception as e:
        FILE_GATE.release()
        _release_item(iid)
        c = get_db()
        try:
            _update_item(c, iid, status="failed", error_message=_dev_err(e)[:500], downloaded_at=_now())
        finally:
            c.close()
        _settle_batch(bid)
        return jsonify({"error": _dev_err(e)}), 502

    token = _stream_begin(bid)
    c = get_db()
    try:
        est = src.total or src.est_total or 0
        _update_item(c, iid, status="downloading", error_message=None, file_name=src.filename,
                     file_type=src.file_type, bytes_done=src.start, bytes_total=est, speed_bps=0)
    finally:
        c.close()
    job = _SaveJob(row, src, bid, token)
    headers = {
        "Content-Disposition": _disposition(src.filename),
        "Cache-Control": "no-store",
        "X-Accel-Buffering": "no",
        "X-Content-Type-Options": "nosniff",
        "Accept-Ranges": "bytes" if src.can_resume else "none",
    }
    if src.length is not None:
        headers["Content-Length"] = str(src.length)
    if src.etag:
        headers["ETag"] = src.etag
    if src.last_modified:
        headers["Last-Modified"] = src.last_modified
    if src.status == 206:
        end = src.start + (src.length or 0) - 1
        headers["Content-Range"] = f"bytes {src.start}-{end}/{src.total if src.total is not None else '*'}"
    return Response(_Relay(job.body(), job.finish), status=src.status, headers=headers,
                    mimetype=(src.content_type or "application/octet-stream").split(";")[0].strip())


# ---- finishing a batch / link preparation -----------------------------------

def _prep_begin(batch_id: str, n: int = 1) -> None:
    with _prep_lock:
        PREPARING[batch_id] = PREPARING.get(batch_id, 0) + n


def _prep_end(batch_id: str) -> None:
    with _prep_lock:
        left = PREPARING.get(batch_id, 1) - 1
        if left > 0:
            PREPARING[batch_id] = left
        else:
            PREPARING.pop(batch_id, None)


def _maybe_finish_remote_batch(batch_id: str) -> None:
    """A batch is finished when its links are prepared and no file is waiting or being sent."""
    with _prep_lock:
        if PREPARING.get(batch_id):
            return
    conn = get_db()
    try:
        row = conn.execute("SELECT status FROM download_batches WHERE id=?", (batch_id,)).fetchone()
        cancelled = is_batch_cancelled(batch_id) or bool(row and row["status"] == "cancelled")
        if row:
            busy = conn.execute(
                "SELECT 1 FROM download_items WHERE batch_id=? AND status IN ('pending','downloading','waiting') LIMIT 1",
                (batch_id,)).fetchone()
            if busy and not cancelled:
                return
            sync_batch_counts(conn, batch_id, status="cancelled" if cancelled else "completed")
    finally:
        conn.close()
    with _cancel_lock:
        ACTIVE_BATCH_CANCELS.pop(batch_id, None)
    LAST_TOUCH.pop(batch_id, None)


def reap_abandoned_batches() -> int:
    """Close batches whose page was closed (nobody polls them): unsent links become 'failed'."""
    now = time.time()
    with _cancel_lock:
        ids = list(ACTIVE_BATCH_CANCELS.keys())
    closed = 0
    for bid in ids:
        if now - LAST_TOUCH.get(bid, now) < IDLE_BATCH_SECONDS or _streams_in_batch(bid) or PREPARING.get(bid):
            continue
        conn = get_db()
        try:
            row = conn.execute("SELECT folder_path FROM download_batches WHERE id=?", (bid,)).fetchone()
            if row is None or not _is_device_batch(row):
                continue
            conn.execute("""UPDATE download_items SET status='failed', downloaded_at=?,
                            error_message='Not saved: the page was closed before this file was sent to the device'
                            WHERE batch_id=? AND status IN ('pending','waiting','downloading')""", (_now(), bid))
            conn.commit()
        finally:
            conn.close()
        _maybe_finish_remote_batch(bid)
        closed += 1
    return closed


def _prepare_remote(batch_id: str, infos: list, opts: dict) -> None:
    """Background: scan pages and read playlists. Files themselves are NOT downloaded here."""
    def work(info):
        iid, url, hint = info["id"], info["url"], info["type_hint"]
        try:
            if is_batch_cancelled(batch_id) or not is_server_running():
                return
            route = resolve_route(url, hint, opts["link_mode"])
            if route == "page":
                scan_page_remote(batch_id, iid, url, opts)
            elif route == "video":
                prepare_video_link(batch_id, iid, url, opts, hint)
        except Exception as e:
            c = get_db()
            try:
                _fail_item(c, iid, str(e))
            finally:
                c.close()
        finally:
            c = get_db()
            try:
                sync_batch_counts(c, batch_id)
            finally:
                c.close()
    try:
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(work, infos))
    finally:
        _prep_end(batch_id)
        _maybe_finish_remote_batch(batch_id)


PAGE_CACHE = collections.OrderedDict()      # page row id -> {"t", "body", "prefetched"}
_page_cache_lock = threading.Lock()


def _cache_page(item_id: int, body, prefetched: dict) -> None:
    keep, size = {}, 0
    for u, (b, ct) in (prefetched or {}).items():
        size += len(b)
        if size > PAGE_CACHE_PREFETCH_BYTES:
            break
        keep[u] = (b, ct)
    with _page_cache_lock:
        PAGE_CACHE[item_id] = {"t": time.time(), "body": body, "prefetched": keep}
        while len(PAGE_CACHE) > PAGE_CACHE_MAX:
            PAGE_CACHE.popitem(last=False)


def _cached_page(item_id):
    with _page_cache_lock:
        e = PAGE_CACHE.get(item_id)
        if e and time.time() - e["t"] > PAGE_CACHE_TTL:
            PAGE_CACHE.pop(item_id, None)
            return None
        return e


def scan_page_remote(batch_id: str, item_id: int, url: str, opts: dict) -> None:
    """Open a page and list the files it uses. Nothing is written anywhere: the files are
    fetched later, while they are being sent to the person's browser as a ZIP."""
    conn = get_db()
    try:
        conn.execute("UPDATE download_items SET status='downloading', error_message=NULL WHERE id=?", (item_id,))
        conn.commit()

        def fetch_page():
            resp = _upstream_get(url, _headers(accept=HTML_ACCEPT))
            try:
                if _is_blocked(resp):
                    raise SiteBlocked(resp.status_code)
                resp.raise_for_status()
                ctype = resp.headers.get("Content-Type", "")
                html_like = ("html" in ctype.lower() or not ctype or ctype.lower().startswith("text/plain"))
                body = _read_capped(resp, MAX_HTML_BYTES) if html_like else None
                return ctype, resp.url, html_like, body
            finally:
                resp.close()

        mode = opts["js_render"]
        blocked = None
        try:
            ctype, final_url, html_like, body = retry_on_network_error(fetch_page, conn, item_id, batch_id)
        except SiteBlocked as e:
            if mode == "off":
                raise Exception(f"{e.status} Forbidden - the site refuses automated downloads. Set "
                                "\"JavaScript pages\" to Auto or Always to open it in a real browser.")
            blocked = e.status
            ctype, final_url, html_like, body = "text/html", url, True, b""

        if html_like and not blocked and "html" not in ctype.lower() and not _looks_like_html(body):
            html_like = False

        if not html_like:
            # not a web page (image, pdf, video ...): it is simply a file to save
            conn.execute("UPDATE download_items SET route='direct', status='pending', error_message=NULL, "
                         "file_type=? WHERE id=?", (_file_type_for(url, ctype), item_id))
            conn.commit()
            return

        html = _decode_body(body, ctype) if not blocked else ""
        notes, rendered = [], None
        wants_browser = blocked or mode == "always" or (mode == "auto" and crawler.looks_js_dependent(html))
        if mode != "off" and wants_browser:
            try:
                apply_network_settings()
                rendered = realbrowser.render(final_url if not blocked else url)
            except realbrowser.BrowserUnavailable as e:
                if blocked:
                    raise Exception(f"Blocked by the site (HTTP {blocked}). {e}")
                notes.append("This page fills itself in with JavaScript, so some files may be missing. " + str(e))
            except realbrowser.BrowserError as e:
                if blocked:
                    raise Exception(f"Blocked by the site (HTTP {blocked}). {e}")
                notes.append(f"Could not load the page in the browser ({e}); only its plain HTML was scanned")
            else:
                html, final_url = rendered.html, rendered.url
                body = html.encode("utf-8")

        slug = _page_slug(final_url)
        with_html = "html" in opts["asset_types"]
        prefetched = {}
        extra = _network_assets(rendered.resources, opts.get("used_only", True)) if rendered else None
        assets, info = discover_assets(html, final_url, opts, prefetched, extra)
        note = None
        if info["skipped_embeds"]:
            note = (f"{info['skipped_embeds']} embedded video(s) / stream(s) found but skipped - tick "
                    "\"Also download embedded YouTube / Vimeo videos and streams\" to download them")
        elif not assets and opts["asset_types"] - {"html"}:
            note = ("No matching files found on this page" if rendered else
                    "No matching files found on this page (it may build its content with JavaScript - "
                    "set \"JavaScript pages\" to Always)")
        if len(assets) > MAX_ASSETS_PER_PAGE:
            note = f"Page has {len(assets)} files - only the first {MAX_ASSETS_PER_PAGE} are included"
            assets = assets[:MAX_ASSETS_PER_PAGE]
        elif assets:
            note = f"{len(assets)} file(s) found - they are sent to your device together as one ZIP"
        note = " · ".join(n for n in notes + [note] if n) or None

        for asset_url, kind in assets:
            meta = {"kind": kind, "dir": ASSET_SUBDIRS[kind], "referer": final_url,
                    "bf": opts["js_render"] != "off", "quality": opts["video_quality"]}
            conn.execute(
                "INSERT INTO download_items (batch_id, url, page_url, file_type, route, parent_id, meta) "
                "VALUES (?, ?, ?, ?, 'asset', ?, ?)",
                (batch_id, asset_url, url, KIND_FILE_TYPE.get(kind, kind), item_id, json.dumps(meta)))
        if with_html:
            page_type, page_name, page_size = "html", f"{slug}/index.html", len(body)
        else:
            page_type, page_name, page_size = "page", f"{slug}/", 0
        conn.execute(
            """UPDATE download_items
               SET status='completed', file_type=?, file_name=?, file_size=?, error_message=?,
                   downloaded_at=?, bytes_done=?, bytes_total=?, meta=? WHERE id=?""",
            (page_type, page_name, page_size, note, _now(), page_size, page_size,
             json.dumps({"slug": slug}), item_id))
        conn.commit()
        _cache_page(item_id, body if with_html else None, prefetched)
    except Exception as e:
        _update_item(conn, item_id, status="failed", error_message=str(e)[:500], downloaded_at=_now())
    finally:
        conn.close()


def prepare_video_link(batch_id: str, item_id: int, url: str, opts: dict, hint: str) -> None:
    """A video-site link stays one row, unless it is a playlist / channel: then every video
    gets its own row (own progress, Save, Retry) and this row only stands for the playlist."""
    quality = "audio" if hint == "audio" else opts["video_quality"]
    if _is_single_video_url(url):
        return
    try:
        listing = list_playlist(url)
    except Exception as e:
        print(f"  [playlist] {url}: {str(e)[:160]}")
        listing = None
    if listing is None:
        return
    title, entries, truncated = listing
    conn = get_db()
    try:
        if not entries:
            _fail_item(conn, item_id, "The playlist is empty or none of its videos can be listed")
            return
        width = max(2, len(str(len(entries))))
        for n, (eurl, _t) in enumerate(entries, 1):
            conn.execute(
                "INSERT INTO download_items (batch_id, url, page_url, file_type, route, parent_id, meta) "
                "VALUES (?, ?, ?, ?, 'video', ?, ?)",
                (batch_id, eurl, url, "audio" if quality == "audio" else "video", item_id,
                 json.dumps({"quality": quality, "prefix": f"{n:0{width}d} - "})))
        note = f"Playlist \"{title}\": {len(entries)} videos added below"
        if truncated:
            note += f" (limit of {MAX_PLAYLIST_ITEMS} reached - set BULK_GRAB_MAX_PLAYLIST to raise it)"
        folder = re.sub(r"[\s_]+", "_", sanitize_filename(title or "playlist")).strip("_")[:80] or "playlist"
        conn.execute(
            """UPDATE download_items SET status='completed', route='playlist', file_type='page', file_name=?,
               file_size=0, error_message=?, downloaded_at=?, bytes_done=0, bytes_total=0, speed_bps=0
               WHERE id=?""", (folder + "/", note, _now(), item_id))
        conn.commit()
    finally:
        conn.close()


# ---- ZIP: many files, one streamed archive ------------------------------------

def _zip_info(arcname: str) -> zipfile.ZipInfo:
    zi = zipfile.ZipInfo(arcname, date_time=time.localtime()[:6])
    zi.external_attr = 0o644 << 16
    zi.compress_type = (zipfile.ZIP_DEFLATED if Path(arcname).suffix.lower() in _ZIP_DEFLATE_EXT
                        else zipfile.ZIP_STORED)
    return zi


def _unique_arc(used: set, arcdir: str, name: str) -> str:
    name = sanitize_filename(name)
    stem, suffix = os.path.splitext(name)
    arc, n = (f"{arcdir}/{name}" if arcdir else name), 1
    while arc.lower() in used:
        arc = f"{arcdir}/{stem}_{n}{suffix}" if arcdir else f"{stem}_{n}{suffix}"
        n += 1
    used.add(arc.lower())
    return arc


def _page_html_for_zip(page_row) -> bytes:
    cached = _cached_page(page_row["id"])
    if cached and cached.get("body") is not None:
        return cached["body"]
    src = open_http(page_row["url"], headers=_headers(accept=HTML_ACCEPT), kind="page")
    try:
        data = bytearray()
        for chunk in src.chunks():
            data.extend(chunk)
            if len(data) > MAX_HTML_BYTES:
                raise Exception("The page is too large")
        return bytes(data)
    finally:
        src.close()


def _is_video_row(row) -> bool:
    return row["route"] == "video" or _meta(row).get("kind") in ("embed", "stream")


def _zip_open_entry(spec, batch_id, auto):
    """Runs in a helper thread: fetch small files ahead of time. Big files and videos are
    opened by the ZIP writer itself when their turn comes."""
    try:
        if spec["kind"] == "index":
            return ("bytes", _page_html_for_zip(spec["page_row"]), "text/html", "index.html", "html")
        row = spec["row"]
        reason = _interrupt_reason(batch_id, row["id"])
        if reason:
            return ("skip", reason)
        if _is_video_row(row):
            return ("lazy",)
        pf = None
        if row["route"] == "asset" and row["parent_id"]:
            cached = _cached_page(row["parent_id"])
            pf = (cached or {}).get("prefetched", {}).get(row["url"])
        src = open_item_source(row, prefetched=pf)
        if isinstance(src, BytesSource) or (src.length is not None and src.length <= ZIP_SMALL_BYTES):
            conn = get_db()
            try:
                data = b"".join(iter_source(src, conn, row["id"], batch_id, auto))
            finally:
                conn.close()
                src.close()
            return ("bytes", data, src.content_type, src.filename, src.file_type)
        return ("src", src)
    except DownloadCancelled as e:
        return ("skip", e.mode)
    except Exception as e:
        return ("err", _dev_err(e))


class _ZipJob:
    def __init__(self, batch_id, specs, token):
        self.batch_id, self.specs, self.token = batch_id, specs, token
        self.done_ids = set()
        self.pool = None
        self.window = collections.deque()

    def body(self):
        bid = self.batch_id
        sink = _ZipSink()
        zf = zipfile.ZipFile(sink, "w", allowZip64=True)
        conn = get_db()
        auto = auto_resume_enabled(bid)
        used, problems = set(), []
        self.pool = pool = ThreadPoolExecutor(max_workers=ZIP_PREFETCH)
        specs_iter = iter(self.specs)

        def fill():
            while len(self.window) < ZIP_PREFETCH + 2:
                spec = next(specs_iter, None)
                if spec is None:
                    return
                self.window.append((spec, pool.submit(_zip_open_entry, spec, bid, auto)))

        try:
            fill()
            while self.window:
                spec, fut = self.window.popleft()
                fill()
                reason = _interrupt_reason(bid)
                if reason:
                    raise DownloadCancelled(mode=reason)
                res = fut.result()
                row = spec.get("row")
                iid = row["id"] if row is not None else None
                label = row["url"] if row is not None else spec["page_row"]["url"]
                _touch(bid)

                if res[0] == "skip":
                    if res[1] == "cancel":
                        raise DownloadCancelled(mode="cancel")
                    if iid:
                        pop_item_control(iid)
                        _update_item(conn, iid, status="stopped", error_message=INTERRUPT_MESSAGES["stop"],
                                     downloaded_at=_now())
                        self.done_ids.add(iid)
                    continue
                if res[0] == "err":
                    if iid:
                        _update_item(conn, iid, status="failed", error_message=res[1][:500], downloaded_at=_now(),
                                     speed_bps=0)
                        self.done_ids.add(iid)
                    problems.append((label, res[1]))
                    continue
                if iid and not _claim_item(iid):
                    problems.append((label, "already being saved on its own"))
                    self.done_ids.add(iid)
                    continue
                src = None
                try:
                    if iid:
                        _update_item(conn, iid, status="downloading", error_message=None, bytes_done=0, speed_bps=0)
                    if res[0] == "lazy":
                        src = open_item_source(row)
                        res = ("src", src)
                    if res[0] == "bytes":
                        _k, data, ctype, fname, ftype = res
                        arc = _unique_arc(used, spec["arcdir"], fname)
                        zf.writestr(_zip_info(arc), data)
                        piece = sink.take()
                        if piece:
                            yield piece
                        if iid:
                            _update_item(conn, iid, status="completed", file_name=arc, file_type=ftype,
                                         file_size=len(data), bytes_done=len(data), bytes_total=len(data),
                                         downloaded_at=_now(), error_message=None, speed_bps=0)
                    else:
                        src = res[1]
                        arc = _unique_arc(used, spec["arcdir"], src.filename)
                        est = src.total or src.est_total or 0
                        _update_item(conn, iid, file_name=arc, file_type=src.file_type, bytes_total=est)
                        meter, last, sent = SpeedMeter(0), 0.0, 0
                        try:
                            with zf.open(_zip_info(arc), "w", force_zip64=True) as dst:
                                for chunk in iter_source(src, conn, iid, bid, auto):
                                    dst.write(chunk)
                                    sent += len(chunk)
                                    piece = sink.take()
                                    if piece:
                                        yield piece
                                    now = time.time()
                                    if now - last >= PROGRESS_INTERVAL:
                                        last = now
                                        _save_progress(conn, iid, sent, max(est, sent) if est else 0, meter.update(sent))
                            _update_item(conn, iid, status="completed", file_size=sent, bytes_done=sent,
                                         bytes_total=sent, downloaded_at=_now(), error_message=None, speed_bps=0)
                        except DownloadCancelled as e:
                            if e.mode == "cancel":
                                raise
                            pop_item_control(iid)
                            _update_item(conn, iid, status="stopped", error_message=INTERRUPT_MESSAGES["stop"],
                                         downloaded_at=_now(), speed_bps=0)
                            problems.append((label, "stopped (incomplete in this ZIP)"))
                        except Exception as e:
                            _update_item(conn, iid, status="failed", error_message=_dev_err(e, sent)[:500],
                                         downloaded_at=_now(), speed_bps=0)
                            problems.append((label, f"{_dev_err(e)} (incomplete in this ZIP)"))
                    if iid:
                        self.done_ids.add(iid)
                except (DownloadCancelled, GeneratorExit):
                    raise
                except Exception as e:
                    if iid:
                        _update_item(conn, iid, status="failed", error_message=_dev_err(e)[:500],
                                     downloaded_at=_now(), speed_bps=0)
                        self.done_ids.add(iid)
                    problems.append((label, _dev_err(e)))
                finally:
                    if src is not None:
                        src.close()
                    if iid:
                        _release_item(iid)
            if problems:
                text = "These files could not be added to the ZIP:\r\n\r\n" + "\r\n".join(
                    f"{u}\r\n    {why}" for u, why in problems) + "\r\n"
                zf.writestr(_zip_info(_unique_arc(used, "", "_not_saved.txt")), text.encode("utf-8"))
            zf.close()
            piece = sink.take()
            if piece:
                yield piece
        finally:
            conn.close()

    def finish(self):
        if self.pool is not None:
            self.pool.shutdown(wait=False, cancel_futures=True)
        for spec, fut in list(self.window):         # opened but never used
            try:
                if fut.done() and not fut.cancelled():
                    r = fut.result()
                    if r and r[0] == "src":
                        r[1].close()
            except Exception:
                pass
        left = [s["row"]["id"] for s in self.specs
                if s.get("row") is not None and s["row"]["id"] not in self.done_ids]
        if left:
            c = get_db()
            try:
                for i in range(0, len(left), 500):
                    part = left[i:i + 500]
                    marks = ",".join("?" * len(part))
                    c.execute(f"""UPDATE download_items SET status='failed', downloaded_at=?, speed_bps=0,
                                  error_message='The ZIP was interrupted before this file was added - click Retry'
                                  WHERE id IN ({marks}) AND status IN ('pending','downloading','waiting')""",
                              [_now()] + part)
                c.commit()
            finally:
                c.close()
        FILE_GATE.release()
        _stream_end(self.token)
        _settle_batch(self.batch_id)


def _zip_response(batch_id: str, specs: list, zip_name: str):
    if not specs:
        return jsonify({"error": "Nothing to save in this ZIP"}), 404
    if not _wait_for_slot(batch_id):
        return jsonify({"error": "The server is busy - try again in a moment"}), 503
    _reopen_batch(batch_id)
    job = _ZipJob(batch_id, specs, _stream_begin(batch_id))
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", zip_name).strip("._") or "bulk_grab"
    return Response(_Relay(job.body(), job.finish), mimetype="application/zip", headers={
        "Content-Disposition": _disposition(safe + ".zip"),
        "Cache-Control": "no-store", "X-Accel-Buffering": "no"})


def zip_for_page(batch, page_row):
    conn = get_db()
    try:
        rows = conn.execute("SELECT * FROM download_items WHERE batch_id=? AND parent_id=? AND route='asset' "
                            "AND status!='downloading' ORDER BY id", (batch["id"], page_row["id"])).fetchall()
    finally:
        conn.close()
    slug = _meta(page_row).get("slug") or _page_slug(page_row["url"])
    specs = []
    if page_row["file_type"] == "html":
        specs.append({"kind": "index", "page_row": page_row, "arcdir": slug})
    for r in rows:
        specs.append({"kind": "item", "row": r, "arcdir": f"{slug}/{_meta(r).get('dir', 'files')}"})
    return _zip_response(batch["id"], specs, slug)


def zip_for_batch(batch):
    conn = get_db()
    try:
        rows = conn.execute("SELECT * FROM download_items WHERE batch_id=? AND status!='downloading' ORDER BY id",
                            (batch["id"],)).fetchall()
    finally:
        conn.close()
    pages = {r["id"]: r for r in rows if r["route"] == "page" and r["status"] == "completed"}
    specs = []
    for r in rows:
        if r["route"] == "page" and r["id"] in pages and r["file_type"] == "html":
            specs.append({"kind": "index", "page_row": r,
                          "arcdir": _meta(r).get("slug") or _page_slug(r["url"])})
        elif r["route"] in ("direct", "video") and r["status"] != "stopped":
            specs.append({"kind": "item", "row": r, "arcdir": ""})
        elif r["route"] == "asset":
            parent = pages.get(r["parent_id"])
            slug = (_meta(parent).get("slug") if parent is not None else "") or "page"
            specs.append({"kind": "item", "row": r, "arcdir": f"{slug}/{_meta(r).get('dir', 'files')}"})
    return _zip_response(batch["id"], specs, f"bulk_grab_{batch['id']}")


def device_save_queue(conn, batch_id: str, limit: int = 40) -> list:
    """What the page should send to the browser next: single files, and pages whose files wait."""
    q = []
    for r in conn.execute("""SELECT id, url, file_name FROM download_items
                             WHERE batch_id=? AND status='pending' AND route IN ('direct','video')
                             ORDER BY id LIMIT ?""", (batch_id, limit)):
        q.append({"k": "f", "id": r["id"], "name": r["url"]})
    if len(q) < limit:
        for r in conn.execute("""SELECT p.id, p.url FROM download_items p
                                 WHERE p.batch_id=? AND p.route='page' AND p.status='completed' AND EXISTS
                                   (SELECT 1 FROM download_items c WHERE c.parent_id=p.id AND c.route='asset'
                                    AND c.status='pending')
                                 ORDER BY p.id LIMIT ?""", (batch_id, limit - len(q))):
            q.append({"k": "z", "id": r["id"], "name": r["url"]})
    return q


def start_remote_download(clean_items: list, options: dict, data: dict):
    """/api/download for a person who is not on the server machine: nothing is written to disk."""
    for it in clean_items:
        try:
            check_public_url(it["url"], force=True)
        except ValueError as e:
            return jsonify({"error": f"{e}: {it['url'][:80]}"}), 400

    join_id = data.get("batch_id")
    if isinstance(join_id, str) and join_id:
        c0 = get_db()
        mine = _own_batch(c0, join_id)
        c0.close()
        with _cancel_lock:
            running = join_id in ACTIVE_BATCH_CANCELS
        if mine and running and _is_device_batch(mine):
            conn = get_db()
            have = {r["url"] for r in conn.execute(
                "SELECT url FROM download_items WHERE batch_id=? AND parent_id IS NULL", (join_id,))}
            fresh = [i for i in clean_items if i["url"] not in have]
            skipped = len(clean_items) - len(fresh)
            if not fresh:
                conn.close()
                return jsonify({"batch_id": join_id, "queued": True, "added": 0, "skipped": skipped,
                                "total": 0, "batch_total": len(have), "folder_path": ""})
            _prep_begin(join_id)
            infos = _insert_batch_items(conn, join_id, fresh, options)
            sync_batch_counts(conn, join_id)
            conn.close()
            _touch(join_id)
            threading.Thread(target=_prepare_remote, args=(join_id, infos, options), daemon=True).start()
            return jsonify({"batch_id": join_id, "queued": True, "added": len(fresh), "skipped": skipped,
                            "total": len(fresh), "batch_total": len(have) + len(fresh), "folder_path": ""})
        # that batch has just finished: fall through and start a new one

    batch_id = uuid.uuid4().hex[:12]
    conn = get_db()
    conn.execute("""INSERT INTO download_batches (id, created_at, folder_path, total_links, status, owner)
                    VALUES (?, ?, ?, ?, 'pending', ?)""",
                 (batch_id, _now(), DEVICE_LABEL, len(clean_items), g.uid))
    conn.commit()
    with _cancel_lock:
        ACTIVE_BATCH_CANCELS[batch_id] = threading.Event()
    _prep_begin(batch_id)
    infos = _insert_batch_items(conn, batch_id, clean_items, options)
    conn.execute("UPDATE download_batches SET status='downloading' WHERE id=?", (batch_id,))
    sync_batch_counts(conn, batch_id, status="downloading")
    conn.close()
    _touch(batch_id)
    threading.Thread(target=_prepare_remote, args=(batch_id, infos, options), daemon=True).start()
    return jsonify({"batch_id": batch_id, "total": len(clean_items), "folder_path": ""})


# ---------------------------------------------------------------------------
# API routes
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    return send_from_directory(str(BASE_DIR), "index.html")


@app.route("/api/config")
def get_config():
    """Return default application configuration such as default download directory."""
    host = is_host_request()
    return jsonify({
        "default_folder": str(DOWNLOAD_BASE) if host else "",
        "base_dir": str(BASE_DIR) if host else "",
        "is_host": host,          # False for people using the tool from another device
        "keep_hours": 0,          # nothing is kept on the server any more (kept for old pages)
        "streaming": not host,    # True: files go straight to this device, never stored on the server
        "max_concurrent": FILE_GATE.limit,
        "history_days": HISTORY_DAYS,
        "server_mode": SERVER_MODE,
        "browser_installed": realbrowser.is_available(),
    })


@app.route("/api/settings", methods=["GET"])
def settings_get():
    """Saved options (link type, file types, video quality, folder...)."""
    return jsonify(_scrub_settings(get_settings(g.uid)))


@app.route("/api/settings", methods=["POST"])
def settings_save():
    """Save one or more options. Send only the ones that changed."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Expected a JSON object"}), 400
    try:
        saved = save_settings(data, g.uid, is_host_request())
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    apply_concurrency(saved["max_concurrent"])
    apply_network_settings()
    return jsonify(_scrub_settings(saved))


@app.route("/api/settings/reset", methods=["POST"])
def settings_reset():
    """Forget all saved options and go back to the defaults."""
    conn = get_db()
    conn.execute("DELETE FROM app_settings WHERE key LIKE ?", (f"u:{g.uid}:%",))
    conn.commit()
    conn.close()
    return jsonify(_scrub_settings(get_settings(g.uid)))


@app.route("/api/download", methods=["POST"])
def start_download():
    if not is_server_running():
        return jsonify({"error": "Server is stopped. Please click 'Start Server' to resume downloads."}), 503

    data = request.get_json(force=True)

    urls_raw = data.get("urls", [])
    items = data.get("items", [])
    host = is_host_request()
    # Only the server machine may choose where files go (its own disk is its own device).
    # Everybody else gets the files streamed straight into their own browser.
    folder_path = (data.get("folder_path") or "").strip() if host else ""
    options = normalize_options(data.get("options"))

    # Default to downloads subfolder in environment directory if not specified
    if not folder_path and host:
        folder_path = str(DOWNLOAD_BASE)

    if not items and urls_raw:
        items = [{"url": u, "type_hint": "auto"} for u in urls_raw]

    if not items:
        return jsonify({"error": "No URLs provided"}), 400

    fp = Path(folder_path) if host else None
    if fp is not None and not fp.exists():
        try:
            fp.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            return jsonify({"error": f"Cannot create folder: {e}"}), 400

    apply_concurrency()

    clean_items, seen_urls = [], set()
    for item in items:
        url = item.get("url", "").strip()
        if url and url not in seen_urls:
            seen_urls.add(url)
            clean_items.append({
                "url": url,
                "type_hint": item.get("type_hint", "auto"),
            })

    if not clean_items:
        return jsonify({"error": "No valid URLs after cleaning"}), 400

    if not host:
        return start_remote_download(clean_items, options, data)

    if SERVER_MODE:
        for it in clean_items:
            try:
                check_public_url(it["url"])
            except ValueError as e:
                return jsonify({"error": f"{e}: {it['url'][:80]}"}), 400

    # Links added while a batch is running join the end of that batch's queue
    join_id = data.get("batch_id")
    if isinstance(join_id, str) and join_id:
        c0 = get_db()
        mine = _own_batch(c0, join_id)       # nobody can add links to somebody else's batch
        c0.close()
        res = add_to_running_batch(join_id, clean_items, options) if mine else None
        if res is not None:
            conn = get_db()
            total = conn.execute("SELECT COUNT(*) FROM download_items WHERE batch_id=? AND page_url IS NULL",
                                 (join_id,)).fetchone()[0]
            conn.close()
            return jsonify({"batch_id": join_id, "queued": True, "added": res["added"],
                            "skipped": res["skipped"], "total": res["added"], "batch_total": total,
                            "folder_path": str(fp) if host else ""})
        # that batch has just finished: fall through and start a new one

    batch_id = uuid.uuid4().hex[:12]
    now = datetime.utcnow().isoformat()

    conn = get_db()
    conn.execute(
        """INSERT INTO download_batches
           (id, created_at, folder_path, total_links, status, owner)
           VALUES (?, ?, ?, ?, 'pending', ?)""",
        (batch_id, now, str(fp), len(clean_items), g.uid),
    )
    conn.commit()
    conn.close()

    cancel_evt = threading.Event()
    with _cancel_lock:
        ACTIVE_BATCH_CANCELS[batch_id] = cancel_evt

    _runner_start(batch_id)     # the batch counts as running from this moment on
    thread = threading.Thread(
        target=process_batch, args=(batch_id, clean_items, str(fp), options), daemon=True
    )
    thread.start()

    return jsonify({"batch_id": batch_id, "total": len(clean_items),
                    "folder_path": str(fp) if host else ""})


@app.route("/api/batch/<batch_id>/cancel", methods=["POST"])
def cancel_batch(batch_id):
    """Cancel an active batch."""
    conn = get_db()
    if not _own_batch(conn, batch_id):
        conn.close()
        return jsonify({"error": "Batch not found"}), 404
    set_batch_cancelled(batch_id)
    if _is_device_batch(_own_batch(conn, batch_id)):
        # nothing is running for files that were not sent yet: close them here
        conn.execute("""UPDATE download_items SET status='failed', downloaded_at=?, error_message='Cancelled by user'
                        WHERE batch_id=? AND status IN ('pending','waiting')""", (_now(), batch_id))
    conn.execute("UPDATE download_batches SET status='cancelled' WHERE id=?", (batch_id,))
    conn.commit()
    sync_batch_counts(conn, batch_id, status='cancelled')
    conn.close()
    if PREPARING.get(batch_id, 0) == 0:
        _maybe_finish_remote_batch(batch_id)
    return jsonify({"ok": True, "message": "Batch cancellation requested"})


def _resume_kind(file_type):
    """Only real asset kinds may be passed on; 'page' / 'html' rows are plain files."""
    return file_type if file_type in KIND_FILE_TYPE else None


def _resume_worker(batch_id: str, row: dict, root: Path):
    """Continue (or restart) one paused / interrupted / stopped file."""
    iid = row["id"]
    try:
        info = json.loads(row["resume_info"] or "{}")
        if info.get("kind") == "video":
            download_video(row["url"], Path(info["dir"]), iid, batch_id,
                           info.get("quality", "best"), root=root,
                           name_prefix=info.get("prefix", ""))
        else:
            download_file(row["url"], Path(info["dir"]), iid, batch_id,
                          referer=row["page_url"], kind=_resume_kind(row["file_type"]),
                          root=root, resume_path=info.get("path"))
    except Exception as e:
        c = get_db()
        _fail_item(c, iid, str(e))
        c.close()
    finally:
        c = get_db()
        sync_batch_counts(c, batch_id)
        c.close()


def resume_items(batch_id: str, rows: list, folder_path: str):
    """Continue files of a finished batch (the batch is shown as running again meanwhile)."""
    root = Path(folder_path)
    try:
        with ThreadPoolExecutor(max_workers=WORKER_THREADS) as pool:
            list(pool.map(lambda r: _resume_worker(batch_id, r, root), rows))
    finally:
        _runner_finish(batch_id)


def _resume_one_while_running(batch_id: str, rows: list, folder_path: str):
    root = Path(folder_path)
    try:
        for r in rows:
            _resume_worker(batch_id, r, root)
    finally:
        _runner_finish(batch_id)


def start_resume(batch_id: str, rows: list, folder_path: str):
    """Queue rows for resuming. Works whether the batch is still running or already finished."""
    conn = get_db()
    for r in rows:
        pop_item_control(r["id"])
    conn.executemany("UPDATE download_items SET status='pending', error_message=NULL WHERE id=?",
                     [(r["id"],) for r in rows])
    with _cancel_lock:
        running = batch_id in ACTIVE_BATCH_CANCELS
        if not running:
            ACTIVE_BATCH_CANCELS[batch_id] = threading.Event()
    sync_batch_counts(conn, batch_id, status=None if running else 'downloading')
    conn.close()
    _runner_start(batch_id)
    target = _resume_one_while_running if running else resume_items
    threading.Thread(target=target, args=(batch_id, rows, folder_path), daemon=True).start()


RESUMABLE_STATUSES = ("failed", "paused", "stopped")


@app.route("/api/batch/<batch_id>/resume", methods=["POST"])
def resume_batch(batch_id):
    """Continue every paused / interrupted file of a finished batch."""
    if not is_server_running():
        return jsonify({"error": "Server is stopped. Please click 'Start Server' first."}), 503
    with _cancel_lock:
        if batch_id in ACTIVE_BATCH_CANCELS:
            return jsonify({"error": "This batch is still running."}), 409

    conn = get_db()
    batch = _own_batch(conn, batch_id)
    if not batch:
        conn.close()
        return jsonify({"error": "Batch not found"}), 404
    if batch["files_deleted"]:
        conn.close()
        return jsonify({"error": _expired_message(batch)}), 410
    rows = [dict(r) for r in conn.execute(
        """SELECT * FROM download_items
           WHERE batch_id=? AND status IN ('failed','paused') AND resume_info IS NOT NULL""",
        (batch_id,)).fetchall()]
    conn.close()
    if not rows:
        return jsonify({"error": "Nothing to resume"}), 400
    start_resume(batch_id, rows, batch["folder_path"])
    return jsonify({"resumed": len(rows)})


def _requeue_worker(item_id: int, batch_id: str, folder_path: str):
    try:
        _requeue_worker_body(item_id, batch_id, folder_path)
    finally:
        _runner_finish(batch_id)       # pairs with the _runner_start() of the "queue" action


def _requeue_worker_body(item_id: int, batch_id: str, folder_path: str):
    """Wait until the file has really paused, then resume it: it shows 'pending' again and
    starts when its turn comes (behind the files that are already waiting)."""
    deadline = time.time() + 180
    row = None
    while time.time() < deadline:
        c = get_db()
        r = c.execute("SELECT * FROM download_items WHERE id=?", (item_id,)).fetchone()
        c.close()
        row = dict(r) if r else None
        if row is None or row["status"] in ("paused", "failed", "stopped", "completed"):
            break
        time.sleep(0.3)
    with _item_ctl_lock:
        still = item_id in REQUEUING
        REQUEUING.discard(item_id)
    if (still and row and row["status"] == "paused" and row["resume_info"]
            and is_server_running() and not is_batch_cancelled(batch_id)):
        start_resume(batch_id, [row], folder_path)     # shows 'pending'; the file waits on hold
        c = get_db()
        c.execute("UPDATE download_items SET error_message=? WHERE id=? AND status='pending'",
                  (HOLD_MESSAGE, item_id))
        c.commit()
        c.close()
    else:
        unhold_item(item_id)


def device_item_action(row: dict, action: str):
    """Row buttons for files that go to the person's device. Pausing is done by the browser's own
    download manager; here a file can be stopped (while it is being sent) or skipped (before)."""
    item_id, status = row["id"], row["status"]
    if action in ("start", "resume"):
        return jsonify({"ok": True})            # the page opens /api/item/<id>/save itself
    if action == "stop":
        if status in ("downloading", "waiting") and item_id in _STREAM_ITEMS:
            set_item_control(item_id, "stop")   # the sender notices within a moment
            return jsonify({"ok": True})
        if status in ("pending", "downloading", "waiting"):
            conn = get_db()
            try:
                _update_item(conn, item_id, status="stopped", error_message="Skipped by user",
                             downloaded_at=_now(), speed_bps=0)
                sync_batch_counts(conn, row["batch_id"])
            finally:
                conn.close()
            _maybe_finish_remote_batch(row["batch_id"])
            return jsonify({"ok": True})
        return jsonify({"ok": True, "already": True})
    return jsonify({"error": "Pausing is done in your browser's download list; use Stop or Retry here"}), 400


@app.route("/api/item/<int:item_id>/<action>", methods=["POST"])
def item_action(item_id, action):
    """Pause / Stop / Resume a single file or video."""
    if action not in ("pause", "stop", "resume", "start", "queue"):
        return jsonify({"error": "Unknown action"}), 404
    conn = get_db()
    row = conn.execute("SELECT * FROM download_items WHERE id=?", (item_id,)).fetchone()
    owned = _own_batch(conn, row["batch_id"]) if row else None
    if not row or not owned:
        conn.close()
        return jsonify({"error": "File not found"}), 404
    row = dict(row)
    status, batch_id = row["status"], row["batch_id"]
    if _is_device_batch(owned):
        conn.close()
        return device_item_action(row, action)
    has_info = bool(row["resume_info"])

    if action == "start":
        # click on "pending": start this file now, without waiting for its turn
        if status in ("downloading", "waiting"):      # already going (double click / page was behind)
            conn.close()
            return jsonify({"ok": True, "already": True})
        if status != "pending":
            conn.close()
            return jsonify({"error": f"Cannot start a file that is {status}"}), 400
        pop_item_control(item_id)          # drop an earlier "will pause / stop" request
        unhold_item(item_id)
        force_item(item_id)
        conn.execute("UPDATE download_items SET error_message=NULL WHERE id=?", (item_id,))
        conn.commit()
        conn.close()
        return jsonify({"ok": True})

    if action == "queue":
        # click on "downloading": put it back in the line (kept data is resumed later)
        if status not in ("downloading", "waiting"):
            conn.close()
            return jsonify({"error": f"Cannot send a file that is {status} back to the queue"}), 400
        batch = conn.execute("SELECT folder_path FROM download_batches WHERE id=?", (batch_id,)).fetchone()
        conn.close()
        unforce_item(item_id)
        hold_item(item_id)
        with _item_ctl_lock:
            REQUEUING.add(item_id)
        c = get_db()
        c.execute("UPDATE download_items SET error_message=? WHERE id=?", ("Going back to pending...", item_id))
        c.commit()
        c.close()
        set_item_control(item_id, "pause")
        # keep the batch "running" until the file is back in the queue: with a single file the
        # batch would otherwise end as soon as that file pauses, and the page would stop refreshing
        _runner_start(batch_id)
        threading.Thread(target=_requeue_worker, args=(item_id, batch_id, batch["folder_path"]),
                         daemon=True).start()
        return jsonify({"ok": True})

    if action in ("pause", "stop"):
        with _item_ctl_lock:
            REQUEUING.discard(item_id)     # the user decided by hand: do not queue it again
        unhold_item(item_id)
        if status in ("pending", "downloading", "waiting"):
            # the download loop notices this within a fraction of a second
            set_item_control(item_id, action)
            if status == "pending":
                conn.execute("UPDATE download_items SET error_message=? WHERE id=?",
                             (("Will pause" if action == "pause" else "Will stop") + " when its turn comes", item_id))
                conn.commit()
            conn.close()
            return jsonify({"ok": True})
        if action == "stop" and status in ("paused", "failed") and has_info:
            # discard what was downloaded so far; Restart begins from zero
            info = json.loads(row["resume_info"])
            _discard_files([info.get("path")] + list(info.get("files") or []))
            info["path"] = None
            info.pop("files", None)
            conn.execute(
                """UPDATE download_items SET status='stopped', error_message=?, bytes_done=0,
                   resume_info=? WHERE id=?""",
                (INTERRUPT_MESSAGES["stop"], json.dumps(info), item_id))
            sync_batch_counts(conn, batch_id)
            conn.close()
            return jsonify({"ok": True})
        conn.close()
        return jsonify({"error": f"Cannot {action} a file that is {status}"}), 400

    # resume
    if not is_server_running():
        conn.close()
        return jsonify({"error": "Server is stopped. Please click 'Start Server' first."}), 503
    if status not in RESUMABLE_STATUSES or not has_info:
        conn.close()
        return jsonify({"error": f"Cannot resume a file that is {status}"}), 400
    batch = conn.execute("SELECT folder_path, files_deleted FROM download_batches WHERE id=?", (batch_id,)).fetchone()
    conn.close()
    if batch["files_deleted"]:
        return jsonify({"error": _expired_message(batch)}), 410
    start_resume(batch_id, [row], batch["folder_path"])
    return jsonify({"ok": True})


@app.route("/api/server/status")
def server_status():
    """Check whether server is active and running."""
    return jsonify({
        "status": SERVER_STATUS,
        "is_running": is_server_running(),
    })


@app.route("/api/server/stop", methods=["POST"])
def stop_server():
    """Stop server operations, cancelling all active downloads."""
    if not is_host_request():
        return jsonify({"error": "Only the computer running the server can stop it."}), 403
    set_server_status("stopped")
    with _cancel_lock:
        active_ids = list(ACTIVE_BATCH_CANCELS.keys())
        for bid in active_ids:
            ACTIVE_BATCH_CANCELS[bid].set()
    conn = get_db()
    for bid in active_ids:
        conn.execute("UPDATE download_batches SET status='cancelled' WHERE id=?", (bid,))
        conn.execute(
            """UPDATE download_items
               SET status='failed', error_message='Server stopped by user', downloaded_at=?
               WHERE batch_id=? AND status IN ('pending', 'downloading', 'waiting')""",
            (datetime.utcnow().isoformat(), bid),
        )
        sync_batch_counts(conn, bid, status='cancelled')
    conn.commit()
    conn.close()
    return jsonify({"ok": True, "status": "stopped", "message": "Server stopped successfully"})


@app.route("/api/server/start", methods=["POST"])
def start_server():
    """Start/resume server operations to accept downloads."""
    if not is_host_request():
        return jsonify({"error": "Only the computer running the server can start it."}), 403
    set_server_status("running")
    return jsonify({"ok": True, "status": "running", "message": "Server started successfully"})


@app.route("/api/stats")
def get_stats():
    """Get overall database counts and active batch status for real-time live displays."""
    conn = get_db()

    # Check if there is an active running batch
    active_batch = None
    with _cancel_lock:
        active_ids = list(ACTIVE_BATCH_CANCELS.keys())
    for active_id in reversed(active_ids):          # newest of *my* running batches
        b = _own_batch(conn, active_id)
        if b and b["status"] in ("downloading", "pending"):
            counts = sync_batch_counts(conn, active_id)
            active_batch = _public_batch(dict(b))
            active_batch.update(counts)
            break

    # Lifetime totals across this person's completed items in SQLite
    own_sql, own_params = _owner_clause()
    totals = conn.execute(f"""
        SELECT
            COUNT(*) AS total_links,
            COALESCE(SUM(status='completed'), 0) AS total_success,
            COALESCE(SUM(status IN ('failed','stopped')), 0) AS total_failed,
            COALESCE(SUM(file_type='image' AND status='completed'), 0) AS total_images,
            COALESCE(SUM(file_type IN ('video','audio') AND status='completed'), 0) AS total_videos,
            COALESCE(SUM(file_type IN ('html','page') AND status='completed'), 0) AS total_pages,
            COALESCE(SUM(file_type='document' AND status='completed'), 0) AS total_documents,
            COALESCE(SUM(file_type NOT IN ('image','video','audio','html','page','document') AND status='completed'), 0) AS total_other
        FROM download_items
        WHERE batch_id IN (SELECT id FROM download_batches WHERE {own_sql})
    """, own_params).fetchone()

    res = {
        "lifetime": dict(totals) if totals else {},
        "active_batch": active_batch,
        "server_status": SERVER_STATUS,
        "is_running": is_server_running(),
    }
    conn.close()
    return jsonify(res)


STATUS_ITEM_LIMIT = 500  # a scanned page can create thousands of rows


@app.route("/api/batch/<batch_id>/status")
def batch_status(batch_id):
    conn = get_db()
    batch = _own_batch(conn, batch_id)
    if not batch:
        conn.close()
        return jsonify({"error": "Batch not found"}), 404

    # Keep SQLite database download_batches table refreshed in real time
    counts = sync_batch_counts(conn, batch_id)
    batch_data = dict(batch)
    batch_data.update(counts)
    batch_data = _public_batch(batch_data)

    items = conn.execute(
        """SELECT * FROM (
               SELECT * FROM download_items WHERE batch_id=? ORDER BY id DESC LIMIT ?
           ) ORDER BY id""",
        (batch_id, STATUS_ITEM_LIMIT),
    ).fetchall()
    items = [dict(r) for r in items]
    extra = {}
    if _is_device_batch(batch):
        _touch(batch_id)
        kids = {r["parent_id"]: dict(r) for r in conn.execute(
            """SELECT parent_id, COUNT(*) AS total, SUM(status='pending') AS pending,
                      SUM(status='completed') AS done, SUM(status IN ('failed','stopped')) AS failed
               FROM download_items WHERE batch_id=? AND route='asset' GROUP BY parent_id""", (batch_id,))}
        for it in items:
            if it.get("route") == "page":
                it["children"] = kids.get(it["id"])
        extra = {"streams": _streams_in_batch(batch_id), "save_queue": device_save_queue(conn, batch_id),
                 "max_concurrent": FILE_GATE.limit}
    conn.close()

    return jsonify({
        "batch": batch_data,
        "items": items,
        "total_items": counts["total_links"],
        **extra,
    })


HISTORY_MAX_PAGE_SIZE = 1000
HISTORY_LINKS_PER_BATCH = 30      # links listed per batch in the history (the rest is "+N more")


def _attach_links(conn, batches: list) -> None:
    """Add the links the person entered (video / audio / document / page links) to each batch.
    Files found *inside* a page have a page_url and are not listed: they come from that page."""
    ids = [b["id"] for b in batches]
    for b in batches:
        b["links"], b["links_more"] = [], 0
    if not ids:
        return
    by_id = {b["id"]: b for b in batches}
    marks = ",".join("?" * len(ids))
    rows = conn.execute(
        f"""SELECT batch_id, url, file_type, file_name, status FROM download_items
            WHERE batch_id IN ({marks}) AND (page_url IS NULL OR page_url = '')
            ORDER BY id""", ids).fetchall()
    for r in rows:
        b = by_id[r["batch_id"]]
        if len(b["links"]) >= HISTORY_LINKS_PER_BATCH:
            b["links_more"] += 1
            continue
        name = r["file_name"] if r["status"] == "completed" else None
        b["links"].append({"url": r["url"], "type": r["file_type"], "name": name, "status": r["status"]})


@app.route("/api/history")
def history():
    """One page of download batches, newest first. ?page=1&page_size=50"""
    page_size = request.args.get("page_size", default=50, type=int)
    page = request.args.get("page", default=1, type=int)
    page_size = max(1, min(page_size, HISTORY_MAX_PAGE_SIZE))

    conn = get_db()
    own_sql, own_params = _owner_clause()
    total = conn.execute(f"SELECT COUNT(*) FROM download_batches WHERE {own_sql}", own_params).fetchone()[0]
    pages = max(1, -(-total // page_size))          # ceiling division
    page = max(1, min(page or 1, pages))            # stay inside the valid range
    batches = conn.execute(
        f"""SELECT * FROM download_batches WHERE {own_sql}
           ORDER BY created_at DESC LIMIT ? OFFSET ?""",
        own_params + (page_size, (page - 1) * page_size),
    ).fetchall()
    shown = [dict(b) for b in batches]
    _attach_links(conn, shown)
    conn.close()
    return jsonify({
        "batches": [_public_batch(b) for b in shown],
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": pages,
    })


@app.route("/api/history/<batch_id>", methods=["DELETE"])
def delete_history(batch_id):
    conn = get_db()
    batch = _own_batch(conn, batch_id)
    if not batch:
        conn.close()
        return jsonify({"error": "Batch not found"}), 404
    if _is_device_batch(batch):
        set_batch_cancelled(batch_id)             # stop anything still being sent for it
    conn.execute("DELETE FROM download_items WHERE batch_id=?", (batch_id,))
    conn.execute("DELETE FROM download_batches WHERE id=?", (batch_id,))
    conn.commit()
    conn.close()
    with _cancel_lock:
        ACTIVE_BATCH_CANCELS.pop(batch_id, None)
    return jsonify({"ok": True})


@app.route("/api/history/<batch_id>/links")
def history_links(batch_id):
    """Every link the person entered for a batch (used by "Download again" and "Copy links")."""
    conn = get_db()
    if not _own_batch(conn, batch_id):
        conn.close()
        return jsonify({"error": "Batch not found"}), 404
    rows = conn.execute("""SELECT url FROM download_items
                           WHERE batch_id=? AND (page_url IS NULL OR page_url = '') ORDER BY id""",
                        (batch_id,)).fetchall()
    conn.close()
    return jsonify({"urls": [r["url"] for r in rows]})


@app.route("/api/history", methods=["DELETE"])
def delete_all_history():
    """
    Remove this person's whole download history (rows in SQLite; files that were saved in a folder
    on the server machine are never touched). A batch that is still running is kept.
    """
    with _runner_lock:
        running = set(BATCH_RUNNERS.keys())
    with _cancel_lock:
        running |= set(ACTIVE_BATCH_CANCELS.keys())
    conn = get_db()
    try:
        own_sql, own_params = _owner_clause()
        rows = conn.execute(f"SELECT id FROM download_batches WHERE {own_sql}",
                            own_params).fetchall()
        doomed = [r for r in rows if r["id"] not in running]
        for r in doomed:
            conn.execute("DELETE FROM download_items WHERE batch_id=?", (r["id"],))
            conn.execute("DELETE FROM download_batches WHERE id=?", (r["id"],))
        conn.commit()
        deleted = len(doomed)
    finally:
        conn.close()
    kept = [r["id"] for r in rows if r["id"] in running]
    return jsonify({"ok": True, "deleted": deleted, "kept_running": len(kept), "kept": kept})


# ---------------------------------------------------------------------------
# Getting the files onto the user's own device
# ---------------------------------------------------------------------------

_ZIP_DEFLATE_EXT = {".html", ".htm", ".css", ".js", ".txt", ".csv", ".json", ".xml", ".svg"}


def _expired_message(batch) -> str:
    if batch["files_deleted"]:
        return ("These files were removed from the server (older versions kept copies there). "
                "Download the links again to save them to your device.")
    return "File not found (it may have been deleted from the folder)"


def _safe_file(root, label):
    """Absolute path of a saved file, or None if it is missing / outside the batch folder."""
    try:
        root_p = Path(root).resolve()
        p = (root_p / label).resolve()
    except (OSError, ValueError):
        return None
    if root_p not in p.parents or not p.is_file():
        return None
    return p


class _ZipSink(io.RawIOBase):
    """Write-only buffer: lets zipfile build an archive without a temp file."""

    def __init__(self):
        self.chunks = []

    def writable(self):
        return True

    def write(self, b):
        self.chunks.append(bytes(b))
        return len(b)

    def take(self):
        data = b"".join(self.chunks)
        self.chunks.clear()
        return data


def _zip_stream(files):
    sink = _ZipSink()
    with zipfile.ZipFile(sink, "w", allowZip64=True) as zf:
        for path, arcname in files:
            info = zipfile.ZipInfo.from_file(path, arcname)
            info.compress_type = (zipfile.ZIP_DEFLATED if path.suffix.lower() in _ZIP_DEFLATE_EXT
                                  else zipfile.ZIP_STORED)
            try:
                with open(path, "rb") as src, zf.open(info, "w", force_zip64=True) as dst:
                    while True:
                        chunk = src.read(1024 * 1024)
                        if not chunk:
                            break
                        dst.write(chunk)
                        yield sink.take()
            except OSError:
                continue          # file vanished meanwhile: skip it
        yield sink.take()
    yield sink.take()


@app.route("/api/item/<int:item_id>/file")
def download_item_file(item_id):
    """Send one finished file to the browser (saved on the person's own device)."""
    conn = get_db()
    row = conn.execute("SELECT * FROM download_items WHERE id=?", (item_id,)).fetchone()
    batch = _own_batch(conn, row["batch_id"]) if row else None
    conn.close()
    if _is_device_batch(batch):
        return save_item(item_id)
    if not row or not batch or row["status"] != "completed" or not row["file_name"]:
        return jsonify({"error": "File not found"}), 404
    path = _safe_file(batch["folder_path"], row["file_name"])
    if not path:
        return jsonify({"error": "The file is no longer in that folder"}), 404
    return send_file(path, as_attachment=True, download_name=path.name)


@app.route("/api/item/<int:item_id>/save")
def save_item(item_id):
    """Send one file straight to the browser: fetched from its source while it is being sent."""
    conn = get_db()
    row = conn.execute("SELECT * FROM download_items WHERE id=?", (item_id,)).fetchone()
    batch = _own_batch(conn, row["batch_id"]) if row else None
    conn.close()
    if not row or not _is_device_batch(batch) or row["route"] not in ("direct", "video", "asset"):
        return jsonify({"error": "File not found"}), 404
    if not is_server_running():
        return jsonify({"error": "The server is stopped"}), 503
    if is_batch_cancelled(row["batch_id"]) or batch["status"] == "cancelled":
        return jsonify({"error": "This batch was cancelled"}), 409
    return save_one_item(dict(row), batch)


@app.route("/api/item/<int:item_id>/zip")
def save_page_zip(item_id):
    """The files found in one scanned page, streamed to the browser as a ZIP."""
    conn = get_db()
    row = conn.execute("SELECT * FROM download_items WHERE id=?", (item_id,)).fetchone()
    batch = _own_batch(conn, row["batch_id"]) if row else None
    conn.close()
    if not row or not _is_device_batch(batch) or row["route"] != "page" or row["status"] != "completed":
        return jsonify({"error": "Page not found"}), 404
    if not is_server_running():
        return jsonify({"error": "The server is stopped"}), 503
    if is_batch_cancelled(row["batch_id"]) or batch["status"] == "cancelled":
        return jsonify({"error": "This batch was cancelled"}), 409
    return zip_for_page(batch, dict(row))


@app.route("/api/batch/<batch_id>/zip")
def download_batch_zip(batch_id):
    """All finished files of a batch as one ZIP, streamed to the browser."""
    conn = get_db()
    batch = _own_batch(conn, batch_id)
    rows = conn.execute(
        """SELECT file_name FROM download_items
           WHERE batch_id=? AND status='completed' AND file_name IS NOT NULL""", (batch_id,)).fetchall() \
        if batch else []
    conn.close()
    if not batch:
        return jsonify({"error": "Batch not found"}), 404
    if _is_device_batch(batch):
        if not is_server_running():
            return jsonify({"error": "The server is stopped"}), 503
        return zip_for_batch(batch)
    if batch["files_deleted"]:
        return jsonify({"error": "The files of this batch were removed from the server"}), 410
    files, seen = [], set()
    for r in rows:
        label = r["file_name"]
        if label in seen or label.endswith("/"):
            continue
        seen.add(label)
        p = _safe_file(batch["folder_path"], label)
        if p:
            files.append((p, label))
    if not files:
        return jsonify({"error": "No finished files to download yet"}), 404
    resp = Response(_zip_stream(files), mimetype="application/zip")
    resp.headers["Content-Disposition"] = f'attachment; filename="bulk_grab_{batch_id}.zip"'
    resp.headers["Cache-Control"] = "no-store"
    return resp


_URL_RE = re.compile(r"""(?:https?://|www\.)[^\s<>"']+""", re.I)


def _clean_url(raw: str) -> str:
    url = raw.rstrip(".,;:!?'\"")
    while url.endswith(")") and url.count(")") > url.count("("):
        url = url[:-1].rstrip(".,;:!?")
    if url.lower().startswith("www."):
        url = "https://" + url
    return url


def _urls_in_text(text: str) -> list:
    return [_clean_url(m) for m in _URL_RE.findall(text or "")]


def _hyperlinks_from_xlsx(data: bytes) -> list:
    """
    URLs behind hyperlinked cells (cell shows "Click here", link goes elsewhere).
    openpyxl's read-only mode can't see these, so read them from the file directly.
    """
    urls = []
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for name in z.namelist():
                if name.startswith("xl/worksheets/_rels/") and name.endswith(".rels"):
                    root = ET.fromstring(z.read(name))
                    for rel in root:
                        if (rel.get("Type", "").endswith("/hyperlink")
                                and rel.get("TargetMode") == "External"):
                            urls.extend(_urls_in_text(rel.get("Target", "")))
    except (zipfile.BadZipFile, ET.ParseError, KeyError):
        pass
    return urls


def _urls_from_workbook(data: bytes, data_only: bool) -> list:
    urls = []
    wb = load_workbook(io.BytesIO(data), read_only=True, data_only=data_only)
    try:
        for sheet in wb.worksheets:
            for row in sheet.iter_rows(values_only=True):
                for value in row:
                    # data_only=False also exposes =HYPERLINK("https://...","text") formulas
                    if isinstance(value, str) and (data_only or value.startswith("=")):
                        urls.extend(_urls_in_text(value))
    finally:
        wb.close()
    return urls


@app.route("/api/import-excel", methods=["POST"])
def import_excel():
    """Read every URL from a spreadsheet (.xlsx/.xlsm/.csv): all sheets, all cells."""
    if "file" not in request.files:
        return jsonify({"error": "No file uploaded"}), 400

    f = request.files["file"]
    name = (f.filename or "").lower()
    data = f.read()
    urls = []
    try:
        if name.endswith((".csv", ".txt")):
            text = data.decode("utf-8-sig", errors="replace")
            for row in csv.reader(io.StringIO(text)):
                for cell in row:
                    urls.extend(_urls_in_text(cell))
        elif name.endswith(".xls"):
            return jsonify({"error": "Old .xls files are not supported - open it in Excel and "
                                     "save as .xlsx (or .csv), then upload again."}), 400
        else:
            urls.extend(_urls_from_workbook(data, data_only=True))
            urls.extend(_urls_from_workbook(data, data_only=False))
            urls.extend(_hyperlinks_from_xlsx(data))
    except Exception as e:
        return jsonify({"error": f"Failed to parse file: {e}"}), 400

    urls = list(dict.fromkeys(urls))
    return jsonify({"urls": urls, "count": len(urls)})


@app.route("/api/detect-types", methods=["POST"])
def detect_types():
    """Batch URL type detection endpoint."""
    data = request.get_json(force=True)
    urls = data.get("urls", [])
    results = []
    for url in urls:
        url = url.strip()
        if not url:
            continue
        detected = detect_url_type(url)
        results.append({"url": url, "detected_type": detected})
    return jsonify({"results": results})


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def _lan_address():
    """Best guess of this computer's address on the local network (for the start-up message)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("10.255.255.255", 1))
            return sock.getsockname()[0]
    except OSError:
        return None


def recover_interrupted_downloads() -> None:
    """A restart (or Railway putting the service to sleep) kills running downloads. Their rows
    would stay 'downloading' for ever and the page would wait for them: mark them as failed."""
    conn = get_db()
    try:
        rows = conn.execute("SELECT DISTINCT batch_id FROM download_items "
                            "WHERE status IN ('pending','downloading','waiting')").fetchall()
        if not rows:
            return
        conn.execute("""UPDATE download_items
                        SET status='failed', downloaded_at=?,
                            error_message='The server was restarted while this was downloading. Add the link again.'
                        WHERE status IN ('pending','downloading','waiting')""",
                     (datetime.utcnow().isoformat(),))
        for r in rows:
            sync_batch_counts(conn, r["batch_id"], status="completed")
        conn.commit()
        print(f"[start-up] {len(rows)} unfinished batch(es) from before the restart were closed", flush=True)
    finally:
        conn.close()


_booted = False
_boot_lock = threading.Lock()


def bootstrap() -> None:
    """One-time start-up work. Runs when the file is started directly (python app.py) and
    also when a production server such as gunicorn imports it (see the end of the file)."""
    global _booted
    with _boot_lock:
        if _booted:
            return
        _booted = True
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        init_db()
        recover_interrupted_downloads()
        apply_concurrency()
        apply_network_settings()
        load_cookies_file()
        if not SERVER_MODE:
            DOWNLOAD_BASE.mkdir(parents=True, exist_ok=True)     # only the server machine saves to a folder
        n = purge_legacy_server_copies()
        if n:
            print(f"[start-up] removed the server copies of {n} visitor(s) kept by an older version", flush=True)
        threading.Thread(target=_maintenance_loop, daemon=True, name="upkeep").start()
        if SERVER_MODE:
            print(f"[server mode] files go straight to each visitor's device (nothing stored here)"
                  f" | history db: {DATA_DIR} | history kept: "
                  f"{('%g days' % HISTORY_DAYS) if HISTORY_DAYS > 0 else 'for ever'}"
                  f" | files at once: {FILE_GATE.limit}"
                  f" | password: {'on' if ACCESS_PASSWORD else 'OFF'}", flush=True)


if __name__ != "__main__" and not os.environ.get("BULK_GRAB_NO_BOOT"):
    bootstrap()                      # imported by gunicorn / flask run


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Bulk Image & Video Downloader")
    ap.add_argument("--host", default=os.environ.get("BULK_GRAB_HOST", "0.0.0.0"),
                    help="0.0.0.0 lets other devices on your network use the tool (default: 127.0.0.1)")
    ap.add_argument("--port", type=int,
                    default=int(os.environ.get("PORT") or os.environ.get("BULK_GRAB_PORT") or "5500"))
    args = ap.parse_args()

    bootstrap()
    print("=" * 60)
    print("  Bulk Image & Video Downloader")
    print(f"  Open http://127.0.0.1:{args.port} in your browser")
    if args.host not in ("127.0.0.1", "localhost"):
        lan = _lan_address()
        if lan:
            print(f"  Other devices on your network: http://{lan}:{args.port}")
        print("  Multi-user mode: every browser has its own history and settings.")
        print("  Other devices get their files streamed straight to their own Downloads folder")
        print("  (nothing is stored on this computer for them).")
    print(f"  Default Destination Folder (this computer): {DOWNLOAD_BASE}")
    if not realbrowser.is_available():
        print("  Browser add-on NOT installed: pages built with JavaScript and Cloudflare-protected sites")
        print("  will not work. Install it once:  pip install playwright   then:  playwright install chromium")
    print("  Press CTRL+C to stop the server at any time")
    print("=" * 60)
    try:
        app.run(debug=False, use_reloader=False, host=args.host, port=args.port, threaded=True)
    except (KeyboardInterrupt, SystemExit):
        _force_exit()
    finally:
        _force_exit()
