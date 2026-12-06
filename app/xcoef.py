#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
XCoef - Traffic Coefficient Manager for 3X-UI (Sanaei panel)

Core idea (exactly-once accounting):
  * The panel itself keeps adding REAL traffic to client_traffics.up/down
    (atomic "up = up + delta" writes).
  * Every cycle XCoef locks the rows, reads the counters and compares them with
    a checkpoint (the value the counter had right after XCoef's previous write).
        real_delta = current - checkpoint
        extra      = real_delta * (k - 1)        (exact integer math + carry)
        counter   += extra                         (atomic add)
        checkpoint = current + extra               (stored in the SAME transaction)
  * Because the checkpoint already contains XCoef's own extra bytes, the extra
    can never be seen as "new usage" again -> no feedback loop, no double charge.
  * The checkpoint lives in a tiny side table inside the panel database so the
    counter update and the checkpoint update are one atomic commit. A crash or
    restart at any point either applies both or neither.
  * Everything else (coefficients, history, reports, events) is stored in a
    separate database (/var/lib/xcoef/state.db).

Python >= 3.8, stdlib only (psycopg2 only for PostgreSQL panels).
"""

import argparse
import contextlib
import datetime
import fcntl
import gzip
import hashlib
import hmac
import http.server
import json
import logging
import logging.handlers
import os
import secrets
import shutil
import signal
import socketserver
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import uuid
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

VERSION = "1.0.0"
SCALE = 10000                      # coefficients are stored as integer k*10000
MAX_COEF = 100
DEFAULT_CONFIG_PATH = os.environ.get("XCOEF_CONFIG", "/etc/xcoef/config.json")
APP_DIR = os.path.dirname(os.path.abspath(__file__))

DEFAULT_CONFIG = {
    "db_type": "sqlite",                     # sqlite | postgres
    "db_path": "/etc/x-ui/x-ui.db",
    "db_dsn": "",
    "state_db": "/var/lib/xcoef/state.db",
    "lock_dir": "/var/lib/xcoef",
    "backup_dir": "/var/lib/xcoef/backups",
    "backup_keep": 10,
    "backup_interval_hours": 24,
    "log_file": "/var/log/xcoef/xcoef.log",
    "log_level": "INFO",
    "interval": 60,                          # seconds between accounting cycles
    "sync_with_panel_writes": True,          # sqlite: run right after the panel commits
    "max_user_rate_mbps": 2000,              # plausibility guard per user (0 = off)
    "calendar": "jalali",                    # jalali | gregorian (monthly reports)
    "panel_service": "x-ui",
    "panel_bin": "/usr/local/x-ui/x-ui",
    "web": {
        "enabled": True,
        "host": "0.0.0.0",
        "port": 2097,
        "base_path": "/xcoef/",
        "username": "admin",
        "password_hash": "",
        "cert_file": "",
        "key_file": "",
        "session_hours": 12,
    },
}

log = logging.getLogger("xcoef")


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
class XCoefError(Exception):
    pass


def parse_coef(value):
    """'1.5' -> 15000. Accepts 0..100 with at most 4 decimals."""
    try:
        d = Decimal(str(value).strip().replace("٫", ".").replace(",", "."))
    except (InvalidOperation, ValueError):
        raise XCoefError("ضریب نامعتبر است: %r" % (value,))
    if not d.is_finite() or d < 0 or d > MAX_COEF:
        raise XCoefError("ضریب باید بین 0 تا %d باشد" % MAX_COEF)
    q = d.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    if q != d:
        raise XCoefError("حداکثر ۴ رقم اعشار مجاز است")
    return int(q * SCALE)


def coef_str(k4):
    if k4 is None:
        return None
    s = str((Decimal(int(k4)) / SCALE).quantize(Decimal("0.0001")))
    s = s.rstrip("0").rstrip(".") if "." in s else s
    return s


def human_bytes(n):
    n = float(n or 0)
    neg = n < 0
    n = abs(n)
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if n < 1024 or unit == "PB":
            s = ("%.2f %s" % (n, unit)) if unit != "B" else ("%d B" % n)
            return ("-" if neg else "") + s
        n /= 1024.0


def g2j(gy, gm, gd):
    """Gregorian -> Jalali (Persian) date."""
    g_d_m = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334]
    gy2 = gy + 1 if gm > 2 else gy
    days = (355666 + 365 * gy + (gy2 + 3) // 4 - (gy2 + 99) // 100
            + (gy2 + 399) // 400 + gd + g_d_m[gm - 1])
    jy = -1595 + 33 * (days // 12053)
    days %= 12053
    jy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        jy += (days - 1) // 365
        days = (days - 1) % 365
    if days < 186:
        jm, jd = 1 + days // 31, 1 + days % 31
    else:
        jm, jd = 7 + (days - 186) // 30, 1 + (days - 186) % 30
    return jy, jm, jd


def local_day_hour(ts):
    t = time.localtime(ts)
    return time.strftime("%Y-%m-%d", t), t.tm_hour


def load_config(path=None):
    path = path or DEFAULT_CONFIG_PATH
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            user = json.load(f)
        web = user.pop("web", {}) or {}
        cfg.update(user)
        cfg["web"].update(web)
    cfg["_path"] = path
    return cfg


def save_config(cfg):
    path = cfg.get("_path") or DEFAULT_CONFIG_PATH
    data = {k: v for k, v in cfg.items() if not k.startswith("_")}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def hash_password(pw, iterations=200000):
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), iterations)
    return "pbkdf2_sha256$%d$%s$%s" % (iterations, salt, dk.hex())


def verify_password(pw, stored):
    try:
        algo, it, salt, hx = stored.split("$")
        dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), int(it))
        return hmac.compare_digest(dk.hex(), hx)
    except Exception:
        return False


def setup_logging(cfg, to_stderr=True):
    level = getattr(logging, str(cfg.get("log_level", "INFO")).upper(), logging.INFO)
    log.setLevel(level)
    log.handlers[:] = []
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    lf = cfg.get("log_file")
    if lf:
        try:
            os.makedirs(os.path.dirname(lf), exist_ok=True)
            fh = logging.handlers.RotatingFileHandler(lf, maxBytes=10 * 1024 * 1024,
                                                      backupCount=5, encoding="utf-8")
            fh.setFormatter(fmt)
            log.addHandler(fh)
        except OSError:
            pass
    if to_stderr:
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(fmt)
        log.addHandler(sh)


@contextlib.contextmanager
def file_lock(path, blocking=True):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
        try:
            fcntl.flock(fd, flags)
        except BlockingIOError:
            raise XCoefError("قفل %s در اختیار پردازش دیگری است" % path)
        yield fd
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _crashpoint(name):
    """Test hook: XCOEF_TEST_CRASH="name:probability" kills the process hard at
    a precise point to prove crash safety. No-op in production."""
    spec = os.environ.get("XCOEF_TEST_CRASH")
    if not spec:
        return
    for part in spec.split(","):
        n, _, prob = part.partition(":")
        if n == name and secrets.randbelow(10000) < float(prob or 1) * 10000:
            os._exit(137)


# --------------------------------------------------------------------------- #
# Panel database adapter (SQLite or PostgreSQL)
# --------------------------------------------------------------------------- #
PANEL_DDL = [
    """CREATE TABLE IF NOT EXISTS xcoef_checkpoint (
        traffic_id BIGINT PRIMARY KEY,
        email TEXT NOT NULL,
        last_up BIGINT NOT NULL,
        last_down BIGINT NOT NULL,
        carry_up BIGINT NOT NULL DEFAULT 0,
        carry_down BIGINT NOT NULL DEFAULT 0,
        inj_up BIGINT NOT NULL DEFAULT 0,
        inj_down BIGINT NOT NULL DEFAULT 0,
        updated_at BIGINT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS xcoef_journal (
        cycle_id TEXT PRIMARY KEY,
        created_at BIGINT NOT NULL,
        payload TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS xcoef_meta (
        k TEXT PRIMARY KEY,
        v TEXT NOT NULL)""",
]


class PanelDB:
    def __init__(self, cfg):
        self.cfg = cfg
        self.kind = cfg.get("db_type", "sqlite")
        if self.kind not in ("sqlite", "postgres"):
            raise XCoefError("db_type نامعتبر: %s" % self.kind)

    # -- connection ---------------------------------------------------------
    def connect(self):
        if self.kind == "sqlite":
            path = self.cfg["db_path"]
            if not os.path.exists(path):
                raise XCoefError("دیتابیس پنل پیدا نشد: %s" % path)
            conn = sqlite3.connect(path, timeout=30, isolation_level=None)
            conn.execute("PRAGMA busy_timeout=30000")
            return conn
        try:
            import psycopg2  # noqa
        except ImportError:
            raise XCoefError("برای PostgreSQL پکیج python3-psycopg2 لازم است")
        conn = psycopg2.connect(self.cfg["db_dsn"])
        conn.autocommit = False
        return conn

    def q(self, sql):
        return sql if self.kind == "sqlite" else sql.replace("?", "%s")

    def execute(self, conn, sql, params=()):
        if self.kind == "sqlite":
            return conn.execute(sql, params)
        cur = conn.cursor()
        cur.execute(self.q(sql), params)
        return cur

    def executemany(self, conn, sql, seq):
        if not seq:
            return
        if self.kind == "sqlite":
            conn.executemany(sql, seq)
        else:
            cur = conn.cursor()
            cur.executemany(self.q(sql), seq)

    def begin(self, conn):
        if self.kind == "sqlite":
            # IMMEDIATE = take the write lock now, so nobody (including the
            # panel) can change the counters between our read and our write.
            conn.execute("BEGIN IMMEDIATE")

    def commit(self, conn):
        if self.kind == "sqlite":
            conn.execute("COMMIT")
        else:
            conn.commit()

    def rollback(self, conn):
        try:
            if self.kind == "sqlite":
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
            else:
                conn.rollback()
        except Exception:
            pass

    # -- schema -------------------------------------------------------------
    def columns(self, conn, table):
        if self.kind == "sqlite":
            return [r[1] for r in conn.execute("PRAGMA table_info(%s)" % table)]
        cur = self.execute(conn, "SELECT column_name FROM information_schema.columns "
                                 "WHERE table_name = ?", (table,))
        cols = [r[0] for r in cur.fetchall()]
        conn.commit()
        return cols

    def check_schema(self, conn):
        cols = self.columns(conn, "client_traffics")
        need = {"id", "email", "up", "down"}
        missing = need - set(cols)
        if not cols:
            raise XCoefError("جدول client_traffics در دیتابیس پنل وجود ندارد")
        if missing:
            raise XCoefError("ستون‌های لازم در client_traffics نیست: %s" % ", ".join(sorted(missing)))
        return cols

    def ensure_tables(self, conn):
        for ddl in PANEL_DDL:
            self.execute(conn, ddl)
        if self.kind != "sqlite":
            conn.commit()

    def data_version(self, conn):
        if self.kind != "sqlite":
            return None
        return conn.execute("PRAGMA data_version").fetchone()[0]

    def journal_mode(self, conn):
        if self.kind != "sqlite":
            return "postgres"
        return conn.execute("PRAGMA journal_mode").fetchone()[0]


# --------------------------------------------------------------------------- #
# State database (separate SQLite file)
# --------------------------------------------------------------------------- #
STATE_DDL = """
CREATE TABLE IF NOT EXISTS settings (k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS user_coef (
    email TEXT PRIMARY KEY, coef INTEGER NOT NULL, note TEXT DEFAULT '',
    updated_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS coef_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, scope TEXT NOT NULL,
    email TEXT, old_value TEXT, new_value TEXT, actor TEXT, source TEXT);
CREATE TABLE IF NOT EXISTS usage_hourly (
    day TEXT NOT NULL, hour INTEGER NOT NULL, traffic_id INTEGER NOT NULL,
    email TEXT NOT NULL, real_up INTEGER NOT NULL DEFAULT 0,
    real_down INTEGER NOT NULL DEFAULT 0, extra_up INTEGER NOT NULL DEFAULT 0,
    extra_down INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, hour, traffic_id));
CREATE INDEX IF NOT EXISTS idx_usage_email ON usage_hourly(email, day);
CREATE TABLE IF NOT EXISTS user_totals (
    traffic_id INTEGER PRIMARY KEY, email TEXT NOT NULL,
    real_up INTEGER NOT NULL DEFAULT 0, real_down INTEGER NOT NULL DEFAULT 0,
    extra_up INTEGER NOT NULL DEFAULT 0, extra_down INTEGER NOT NULL DEFAULT 0,
    last_coef INTEGER, last_calc INTEGER, first_seen INTEGER, deleted INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, level TEXT NOT NULL,
    kind TEXT NOT NULL, email TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS cycles (
    cycle_id TEXT PRIMARY KEY, ts INTEGER NOT NULL, reason TEXT, duration_ms INTEGER,
    users INTEGER, changed INTEGER, real_bytes INTEGER, extra_bytes INTEGER,
    enabled INTEGER, status TEXT, error TEXT);
CREATE INDEX IF NOT EXISTS idx_cycles_ts ON cycles(ts);
CREATE TABLE IF NOT EXISTS backups (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, path TEXT NOT NULL,
    size INTEGER, reason TEXT);
"""


class StateDB:
    def __init__(self, path):
        self.path = path
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.conn = sqlite3.connect(path, timeout=30, isolation_level=None,
                                    check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=FULL")
            self.conn.execute("PRAGMA busy_timeout=30000")
            self.conn.executescript(STATE_DDL)
            if self.get("enabled") is None:
                self.set("enabled", "1")
            if self.get("global_coef") is None:
                self.set("global_coef", str(SCALE))
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    @contextlib.contextmanager
    def tx(self):
        with self.lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
                self.conn.execute("COMMIT")
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise

    def query(self, sql, params=()):
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def one(self, sql, params=()):
        r = self.query(sql, params)
        return r[0] if r else None

    def get(self, k, default=None):
        with self.lock:
            r = self.conn.execute("SELECT v FROM settings WHERE k=?", (k,)).fetchone()
        return r[0] if r else default

    def set(self, k, v, conn=None):
        sql = ("INSERT INTO settings(k,v) VALUES(?,?) "
               "ON CONFLICT(k) DO UPDATE SET v=excluded.v")
        if conn is not None:
            conn.execute(sql, (k, str(v)))
        else:
            with self.lock:
                self.conn.execute(sql, (k, str(v)))

    def event(self, level, kind, email=None, detail="", conn=None):
        sql = "INSERT INTO events(ts,level,kind,email,detail) VALUES(?,?,?,?,?)"
        args = (int(time.time()), level, kind, email,
                detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False))
        if conn is not None:
            conn.execute(sql, args)
        else:
            with self.lock:
                self.conn.execute(sql, args)
        getattr(log, {"error": "error", "warn": "warning"}.get(level, "info"))(
            "[%s] %s %s", kind, email or "", args[4])

    # -- runtime settings ---------------------------------------------------
    def runtime(self):
        return {
            "enabled": self.get("enabled", "1") == "1",
            "global": int(self.get("global_coef", str(SCALE))),
            "overrides": {r["email"]: int(r["coef"]) for r in
                          self.query("SELECT email, coef FROM user_coef")},
        }

    def is_imported(self, cycle_id):
        return self.one("SELECT 1 AS x FROM cycles WHERE cycle_id=?", (cycle_id,)) is not None

    def import_journal(self, payload):
        """Idempotently fold one committed cycle into the reporting tables."""
        cid = payload["cycle_id"]
        with self.tx() as c:
            if c.execute("SELECT 1 FROM cycles WHERE cycle_id=?", (cid,)).fetchone():
                return False
            ts = int(payload["ts"])
            day, hour = local_day_hour(ts)
            real_total = extra_total = changed = 0
            for it in payload.get("items", []):
                tid, email = it["id"], it["email"]
                du, dd, eu, ed = it["du"], it["dd"], it["eu"], it["ed"]
                if du or dd or eu or ed:
                    changed += 1
                    real_total += du + dd
                    extra_total += eu + ed
                    c.execute(
                        "INSERT INTO usage_hourly(day,hour,traffic_id,email,real_up,real_down,"
                        "extra_up,extra_down) VALUES(?,?,?,?,?,?,?,?) "
                        "ON CONFLICT(day,hour,traffic_id) DO UPDATE SET "
                        "email=excluded.email, real_up=real_up+excluded.real_up, "
                        "real_down=real_down+excluded.real_down, "
                        "extra_up=extra_up+excluded.extra_up, extra_down=extra_down+excluded.extra_down",
                        (day, hour, tid, email, du, dd, eu, ed))
                c.execute(
                    "INSERT INTO user_totals(traffic_id,email,real_up,real_down,extra_up,extra_down,"
                    "last_coef,last_calc,first_seen,deleted) VALUES(?,?,?,?,?,?,?,?,?,0) "
                    "ON CONFLICT(traffic_id) DO UPDATE SET email=excluded.email, "
                    "real_up=real_up+excluded.real_up, real_down=real_down+excluded.real_down, "
                    "extra_up=extra_up+excluded.extra_up, extra_down=extra_down+excluded.extra_down, "
                    "last_coef=excluded.last_coef, last_calc=excluded.last_calc, deleted=0",
                    (tid, email, du, dd, eu, ed, it.get("k"), ts, ts))
            for ev in payload.get("events", []):
                lvl = ev.get("level", "info")
                c.execute("INSERT INTO events(ts,level,kind,email,detail) VALUES(?,?,?,?,?)",
                          (ts, lvl, ev["kind"], ev.get("email"),
                           json.dumps(ev.get("detail", {}), ensure_ascii=False)))
                if ev["kind"] == "deleted":
                    c.execute("UPDATE user_totals SET deleted=1 WHERE traffic_id=?",
                              (ev.get("id"),))
                if ev["kind"] == "renamed":
                    d = ev.get("detail", {})
                    self._migrate_override(c, d.get("old"), d.get("new"), ts)
            c.execute("INSERT INTO cycles(cycle_id,ts,reason,duration_ms,users,changed,real_bytes,"
                      "extra_bytes,enabled,status,error) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                      (cid, ts, payload.get("reason"), payload.get("duration_ms"),
                       payload.get("users"), changed, real_total, extra_total,
                       1 if payload.get("enabled") else 0, "ok", None))
        return True

    @staticmethod
    def _migrate_override(c, old, new, ts):
        if not old or not new:
            return
        r = c.execute("SELECT coef FROM user_coef WHERE email=?", (old,)).fetchone()
        if r and not c.execute("SELECT 1 FROM user_coef WHERE email=?", (new,)).fetchone():
            c.execute("UPDATE user_coef SET email=?, updated_at=? WHERE email=?", (new, ts, old))
            c.execute("INSERT INTO coef_history(ts,scope,email,old_value,new_value,actor,source) "
                      "VALUES(?,?,?,?,?,?,?)", (ts, "rename", new, old, new, "system", "auto"))

    def prune(self):
        now = int(time.time())
        with self.tx() as c:
            c.execute("DELETE FROM cycles WHERE ts < ?", (now - 35 * 86400,))
            c.execute("DELETE FROM events WHERE ts < ?", (now - 180 * 86400,))
            cutoff = time.strftime("%Y-%m-%d", time.localtime(now - 800 * 86400))
            c.execute("DELETE FROM usage_hourly WHERE day < ?", (cutoff,))


# --------------------------------------------------------------------------- #
# Accounting engine
# --------------------------------------------------------------------------- #
class Engine:
    def __init__(self, cfg, state):
        self.cfg = cfg
        self.state = state
        self.panel = PanelDB(cfg)
        self.cycle_lock_path = os.path.join(cfg.get("lock_dir", "/var/lib/xcoef"), "cycle.lock")
        self.mem_lock = threading.Lock()
        self.last = {"ts": None, "status": "starting", "error": None, "duration_ms": None,
                     "changed": 0, "users": 0}
        self.cycle_count = 0
        self.started_at = time.time()

    # -- public -------------------------------------------------------------
    def run_cycle(self, reason="scheduled"):
        with self.mem_lock, file_lock(self.cycle_lock_path):
            return self._cycle(reason)

    def settle_and(self, fn, reason="settle"):
        """Account all traffic with the OLD settings, then apply fn() while the
        lock is still held, so a coefficient change is never applied backwards."""
        with self.mem_lock, file_lock(self.cycle_lock_path):
            try:
                self._cycle(reason)
            except Exception as e:
                log.warning("settle cycle failed (%s); applying change anyway", e)
            return fn()

    def import_pending(self, conn=None):
        own = conn is None
        if own:
            conn = self.panel.connect()
        try:
            self.panel.ensure_tables(conn)
            rows = self.panel.execute(conn, "SELECT cycle_id, payload FROM xcoef_journal "
                                            "ORDER BY created_at").fetchall()
            if self.panel.kind != "sqlite":
                conn.commit()
            n = 0
            for cid, payload in rows:
                self.state.import_journal(json.loads(payload))
                _crashpoint("after_state_import")
                self.panel.execute(conn, "DELETE FROM xcoef_journal WHERE cycle_id = ?", (cid,))
                if self.panel.kind != "sqlite":
                    conn.commit()
                n += 1
            return n
        finally:
            if own:
                conn.close()

    # -- core ---------------------------------------------------------------
    def _effective(self, rt, email):
        if not rt["enabled"]:
            return SCALE, "disabled"
        if email in rt["overrides"]:
            return rt["overrides"][email], "user"
        return rt["global"], "global"

    def _cycle(self, reason):
        t0 = time.time()
        rt = self.state.runtime()
        conn = self.panel.connect()
        p = self.panel
        try:
            p.check_schema(conn)
            p.ensure_tables(conn)
            # import leftovers from a previous crash before doing new work
            self.import_pending(conn)

            p.begin(conn)
            try:
                meta = dict(p.execute(conn, "SELECT k, v FROM xcoef_meta").fetchall())
                lock_sql = "" if p.kind == "sqlite" else " FOR UPDATE"
                rows = p.execute(conn, "SELECT id, email, up, down FROM client_traffics "
                                       "ORDER BY id" + lock_sql).fetchall()
                cps = {}
                for r in p.execute(conn, "SELECT traffic_id, email, last_up, last_down, carry_up, "
                                         "carry_down, inj_up, inj_down FROM xcoef_checkpoint").fetchall():
                    cps[int(r[0])] = list(r)
                now = time.time()
                cycle_id = "%d-%s" % (int(now * 1000), uuid.uuid4().hex[:8])
                events, items = [], []
                bootstrap = "install_id" not in meta
                if bootstrap:
                    install_id = uuid.uuid4().hex
                    prev_id = self.state.get("install_id")
                    if prev_id:
                        events.append({"kind": "rebaseline", "level": "warn", "detail": {
                            "msg": "checkpoint table missing/changed in panel DB; all users "
                                   "re-baselined (traffic since last checkpoint not multiplied)"}})
                    else:
                        events.append({"kind": "bootstrap", "level": "info",
                                       "detail": {"users": len(rows)}})
                    cps = {}
                    p.execute(conn, "DELETE FROM xcoef_checkpoint")
                else:
                    install_id = meta["install_id"]
                    if self.state.get("install_id") not in (None, install_id):
                        events.append({"kind": "panel_db_changed", "level": "warn", "detail": {
                            "msg": "panel DB was restored/replaced; continuing from its own "
                                   "checkpoints"}})
                last_cycle_ts = float(meta.get("last_cycle_ts", now))
                elapsed = max(1.0, now - last_cycle_ts)
                rate = float(self.cfg.get("max_user_rate_mbps") or 0) * 125000.0  # bytes/s
                limit = (rate * elapsed + 64 * 1024 * 1024) if rate > 0 else None

                upd_traffic, upsert_cp = [], []
                seen = set()
                ts_i = int(now)
                for tid, email, up, down in rows:
                    tid, up, down = int(tid), int(up or 0), int(down or 0)
                    email = email or ""
                    seen.add(tid)
                    cp = cps.get(tid)
                    du = dd = 0
                    carry_u = carry_d = inj_u = inj_d = 0
                    ev = None
                    if bootstrap:
                        ev = None
                    elif cp is None:
                        du, dd = up, down
                        ev = "new"
                    else:
                        _, old_email, last_u, last_d, carry_u, carry_d, inj_u, inj_d = cp
                        last_u, last_d = int(last_u), int(last_d)
                        carry_u, carry_d = int(carry_u), int(carry_d)
                        inj_u, inj_d = int(inj_u), int(inj_d)
                        if old_email != email:
                            events.append({"kind": "renamed", "email": email, "id": tid,
                                           "detail": {"old": old_email, "new": email}})
                        if up < last_u or down < last_d:
                            # counter went down: traffic reset / renewal / manual edit.
                            # Safe choice: re-baseline, never charge the current value again.
                            events.append({"kind": "reset", "email": email, "id": tid,
                                           "detail": {"before": last_u + last_d,
                                                      "now": up + down}})
                            carry_u = carry_d = inj_u = inj_d = 0
                        else:
                            du, dd = up - last_u, down - last_d
                    if limit is not None and (du + dd) > limit:
                        events.append({"kind": "anomaly", "level": "warn", "email": email,
                                       "id": tid, "detail": {
                                           "delta": du + dd, "limit": int(limit),
                                           "elapsed": int(elapsed), "first_seen": ev == "new",
                                           "msg": "delta larger than plausible rate; treated as "
                                                  "manual edit/import and NOT multiplied"}})
                        du = dd = 0
                    if ev == "new":
                        events.append({"kind": "new", "email": email, "id": tid,
                                       "detail": {"initial": up + down}})
                    k4, src = self._effective(rt, email)
                    eu = ed = 0
                    if du or dd:
                        nu = du * (k4 - SCALE) + carry_u
                        nd = dd * (k4 - SCALE) + carry_d
                        eu, carry_u = nu // SCALE, nu % SCALE
                        ed, carry_d = nd // SCALE, nd % SCALE
                        # never push a counter below its last checkpoint (k < 1 safety)
                        eu = max(eu, -du)
                        ed = max(ed, -dd)
                    if eu or ed:
                        upd_traffic.append((eu, ed, tid))
                    new_u, new_d = up + eu, down + ed
                    changed = (bootstrap or cp is None or du or dd or eu or ed
                               or new_u != int(cp[2]) or new_d != int(cp[3])
                               or cp[1] != email)
                    if changed:
                        upsert_cp.append((tid, email, new_u, new_d, carry_u, carry_d,
                                          inj_u + eu, inj_d + ed, ts_i))
                    if du or dd or eu or ed:
                        items.append({"id": tid, "email": email, "du": du, "dd": dd,
                                      "eu": eu, "ed": ed, "k": k4, "src": src})
                deleted = [tid for tid in cps if tid not in seen]
                for tid in deleted:
                    events.append({"kind": "deleted", "email": cps[tid][1], "id": tid,
                                   "detail": {}})

                # ---- writes: all inside the same locked transaction ----------
                p.executemany(conn, "UPDATE client_traffics SET up = up + ?, down = down + ? "
                                    "WHERE id = ?", upd_traffic)
                p.executemany(conn,
                              "INSERT INTO xcoef_checkpoint(traffic_id,email,last_up,last_down,"
                              "carry_up,carry_down,inj_up,inj_down,updated_at) "
                              "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(traffic_id) DO UPDATE SET "
                              "email=excluded.email, last_up=excluded.last_up, "
                              "last_down=excluded.last_down, carry_up=excluded.carry_up, "
                              "carry_down=excluded.carry_down, inj_up=excluded.inj_up, "
                              "inj_down=excluded.inj_down, updated_at=excluded.updated_at",
                              upsert_cp)
                if deleted:
                    p.executemany(conn, "DELETE FROM xcoef_checkpoint WHERE traffic_id = ?",
                                  [(t,) for t in deleted])
                metas = [("install_id", install_id), ("last_cycle_ts", "%.3f" % now),
                         ("version", VERSION)]
                p.executemany(conn, "INSERT INTO xcoef_meta(k,v) VALUES(?,?) ON CONFLICT(k) "
                                    "DO UPDATE SET v=excluded.v", metas)
                payload = {"cycle_id": cycle_id, "ts": now, "reason": reason,
                           "enabled": rt["enabled"], "users": len(rows), "items": items,
                           "events": events,
                           "duration_ms": int((time.time() - t0) * 1000)}
                p.execute(conn, "INSERT INTO xcoef_journal(cycle_id,created_at,payload) "
                                "VALUES(?,?,?)", (cycle_id, ts_i, json.dumps(payload)))
                _crashpoint("before_commit")
                p.commit(conn)
                _crashpoint("after_commit")
            except BaseException:
                p.rollback(conn)
                raise
            # ---- after commit: fold the journal into the state DB -----------
            if self.state.get("install_id") != install_id:
                self.state.set("install_id", install_id)
            self.import_pending(conn)
            self.cycle_count += 1
            self.last = {"ts": now, "status": "ok", "error": None,
                         "duration_ms": int((time.time() - t0) * 1000),
                         "changed": len(items), "users": len(rows), "reason": reason}
            self.state.set("last_cycle", json.dumps(self.last))
            extra_sum = sum(i["eu"] + i["ed"] for i in items)
            real_sum = sum(i["du"] + i["dd"] for i in items)
            log.info("cycle %s reason=%s users=%d changed=%d real=%s extra=%s enabled=%s (%dms)",
                     cycle_id, reason, len(rows), len(items), human_bytes(real_sum),
                     human_bytes(extra_sum), rt["enabled"], self.last["duration_ms"])
            for it in items:
                log.debug("  %s id=%s real=+%d/+%d extra=+%d/+%d k=%s", it["email"], it["id"],
                          it["du"], it["dd"], it["eu"], it["ed"], coef_str(it["k"]))
            return payload
        except Exception as e:
            self.last = {"ts": time.time(), "status": "error", "error": str(e),
                         "duration_ms": int((time.time() - t0) * 1000), "changed": 0,
                         "users": self.last.get("users", 0), "reason": reason}
            try:
                self.state.set("last_cycle", json.dumps(self.last))
                self.state.event("error", "cycle_error", None, str(e))
            except Exception:
                pass
            raise
        finally:
            conn.close()

    # -- refund: remove extra charged since last reset ---------------------
    def refund(self, email, actor="cli"):
        def op():
            conn = self.panel.connect()
            p = self.panel
            try:
                p.ensure_tables(conn)
                p.begin(conn)
                try:
                    lock_sql = "" if p.kind == "sqlite" else " FOR UPDATE"
                    r = p.execute(conn, "SELECT id, up, down FROM client_traffics WHERE email = ?"
                                  + lock_sql, (email,)).fetchone()
                    if not r:
                        raise XCoefError("کاربر پیدا نشد: %s" % email)
                    tid, up, down = int(r[0]), int(r[1]), int(r[2])
                    cp = p.execute(conn, "SELECT inj_up, inj_down, last_up, last_down FROM "
                                         "xcoef_checkpoint WHERE traffic_id = ?", (tid,)).fetchone()
                    if not cp:
                        raise XCoefError("برای این کاربر چک‌پوینتی وجود ندارد")
                    iu, idn = min(int(cp[0]), up), min(int(cp[1]), down)
                    p.execute(conn, "UPDATE client_traffics SET up = up - ?, down = down - ? "
                                    "WHERE id = ?", (iu, idn, tid))
                    p.execute(conn, "UPDATE xcoef_checkpoint SET last_up = last_up - ?, "
                                    "last_down = last_down - ?, inj_up = inj_up - ?, "
                                    "inj_down = inj_down - ? WHERE traffic_id = ?",
                              (iu, idn, iu, idn, tid))
                    now = time.time()
                    cid = "%d-%s" % (int(now * 1000), uuid.uuid4().hex[:8])
                    payload = {"cycle_id": cid, "ts": now, "reason": "refund", "enabled": True,
                               "users": 1, "items": [{"id": tid, "email": email, "du": 0, "dd": 0,
                                                      "eu": -iu, "ed": -idn, "k": None}],
                               "events": [{"kind": "refund", "email": email, "id": tid,
                                           "detail": {"up": iu, "down": idn, "actor": actor}}]}
                    p.execute(conn, "INSERT INTO xcoef_journal(cycle_id,created_at,payload) "
                                    "VALUES(?,?,?)", (cid, int(now), json.dumps(payload)))
                    p.commit(conn)
                except BaseException:
                    p.rollback(conn)
                    raise
                self.import_pending(conn)
                return {"email": email, "refunded_up": iu, "refunded_down": idn}
            finally:
                conn.close()
        return self.settle_and(op, reason="settle-refund")

    # -- read-only views ----------------------------------------------------
    def panel_rows(self):
        conn = self.panel.connect()
        try:
            cols = set(self.panel.check_schema(conn))
            extra = [c for c in ("total", "enable", "expiry_time", "inbound_id", "last_online")
                     if c in cols]
            sql = "SELECT id, email, up, down%s FROM client_traffics ORDER BY id" % (
                "".join(", " + c for c in extra))
            rows = self.panel.execute(conn, sql).fetchall()
            names = ["id", "email", "up", "down"] + extra
            out = [dict(zip(names, r)) for r in rows]
            cps = {}
            try:
                for r in self.panel.execute(conn, "SELECT traffic_id, inj_up, inj_down, last_up, "
                                                  "last_down FROM xcoef_checkpoint").fetchall():
                    cps[int(r[0])] = r
            except Exception:
                pass
            if self.panel.kind != "sqlite":
                conn.commit()
            for o in out:
                cp = cps.get(int(o["id"]))
                o["inj_since_reset"] = (int(cp[1]) + int(cp[2])) if cp else 0
                o["pending"] = ((int(o["up"]) - int(cp[3])) + (int(o["down"]) - int(cp[4]))) \
                    if cp else None
            return out
        finally:
            conn.close()


# --------------------------------------------------------------------------- #
# Backups
# --------------------------------------------------------------------------- #
def make_backup(cfg, state, reason="manual"):
    bdir = cfg["backup_dir"]
    os.makedirs(bdir, exist_ok=True)
    os.chmod(bdir, 0o700)
    stamp = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    if cfg["db_type"] == "sqlite":
        tmp = os.path.join(bdir, "x-ui-%s.db" % stamp)
        src = sqlite3.connect(cfg["db_path"], timeout=30)
        dst = sqlite3.connect(tmp)
        try:
            src.backup(dst)           # online, consistent snapshot
        finally:
            dst.close()
            src.close()
        out = tmp + ".gz"
        with open(tmp, "rb") as fi, gzip.open(out, "wb", compresslevel=6) as fo:
            shutil.copyfileobj(fi, fo)
        os.remove(tmp)
    else:
        out = os.path.join(bdir, "x-ui-%s.sql.gz" % stamp)
        if shutil.which("pg_dump"):
            with gzip.open(out, "wb") as fo:
                pr = subprocess.run(["pg_dump", "--no-owner", cfg["db_dsn"]],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
                if pr.returncode != 0:
                    raise XCoefError("pg_dump failed: %s" % pr.stderr.decode()[:300])
                fo.write(pr.stdout)
        else:
            out = os.path.join(bdir, "client_traffics-%s.json.gz" % stamp)
            p = PanelDB(cfg)
            conn = p.connect()
            try:
                cur = p.execute(conn, "SELECT * FROM client_traffics")
                names = [d[0] for d in cur.description]
                data = [dict(zip(names, r)) for r in cur.fetchall()]
                conn.commit()
            finally:
                conn.close()
            with gzip.open(out, "wt", encoding="utf-8") as fo:
                json.dump(data, fo, default=str)
    os.chmod(out, 0o600)
    size = os.path.getsize(out)
    with state.tx() as c:
        c.execute("INSERT INTO backups(ts,path,size,reason) VALUES(?,?,?,?)",
                  (int(time.time()), out, size, reason))
    state.set("last_backup_ts", int(time.time()))
    state.event("info", "backup", None, {"path": out, "size": size, "reason": reason})
    # retention
    keep = int(cfg.get("backup_keep", 10))
    files = sorted([os.path.join(bdir, f) for f in os.listdir(bdir) if f.startswith(("x-ui-", "client_traffics-"))],
                   key=os.path.getmtime, reverse=True)
    for f in files[keep:]:
        try:
            os.remove(f)
        except OSError:
            pass
    return out


# --------------------------------------------------------------------------- #
# Settings changes (always "settle first")
# --------------------------------------------------------------------------- #
class Manager:
    def __init__(self, cfg, state, engine):
        self.cfg, self.state, self.engine = cfg, state, engine

    def _hist(self, c, scope, email, old, new, actor, source):
        c.execute("INSERT INTO coef_history(ts,scope,email,old_value,new_value,actor,source) "
                  "VALUES(?,?,?,?,?,?,?)", (int(time.time()), scope, email, old, new, actor, source))

    def set_global(self, value, actor="cli", source="cli"):
        k4 = parse_coef(value)

        def op():
            old = int(self.state.get("global_coef", str(SCALE)))
            with self.state.tx() as c:
                self.state.set("global_coef", k4, conn=c)
                self._hist(c, "global", None, coef_str(old), coef_str(k4), actor, source)
            self.state.event("info", "global_coef", None, "%s -> %s by %s" % (
                coef_str(old), coef_str(k4), actor))
            return coef_str(k4)
        return self.engine.settle_and(op)

    def set_user(self, email, value, note="", actor="cli", source="cli"):
        email = (email or "").strip()
        if not email:
            raise XCoefError("ایمیل کاربر خالی است")
        k4 = parse_coef(value)

        def op():
            old = self.state.one("SELECT coef FROM user_coef WHERE email=?", (email,))
            with self.state.tx() as c:
                c.execute("INSERT INTO user_coef(email,coef,note,updated_at) VALUES(?,?,?,?) "
                          "ON CONFLICT(email) DO UPDATE SET coef=excluded.coef, "
                          "note=excluded.note, updated_at=excluded.updated_at",
                          (email, k4, note or "", int(time.time())))
                self._hist(c, "user", email, coef_str(old["coef"]) if old else None,
                           coef_str(k4), actor, source)
            self.state.event("info", "user_coef", email, "%s -> %s by %s" % (
                coef_str(old["coef"]) if old else "global", coef_str(k4), actor))
            return coef_str(k4)
        return self.engine.settle_and(op)

    def unset_user(self, email, actor="cli", source="cli"):
        def op():
            old = self.state.one("SELECT coef FROM user_coef WHERE email=?", (email,))
            if not old:
                raise XCoefError("ضریب اختصاصی برای %s وجود ندارد" % email)
            with self.state.tx() as c:
                c.execute("DELETE FROM user_coef WHERE email=?", (email,))
                self._hist(c, "user", email, coef_str(old["coef"]), None, actor, source)
            self.state.event("info", "user_coef_removed", email, "by %s" % actor)
            return True
        return self.engine.settle_and(op)

    def set_enabled(self, enabled, actor="cli", source="cli"):
        def op():
            old = self.state.get("enabled", "1")
            new = "1" if enabled else "0"
            with self.state.tx() as c:
                self.state.set("enabled", new, conn=c)
                self._hist(c, "system", None, "on" if old == "1" else "off",
                           "on" if enabled else "off", actor, source)
            self.state.event("info", "system_toggle", None, "%s by %s" % (
                "enabled" if enabled else "disabled", actor))
            return enabled
        return self.engine.settle_and(op)


# --------------------------------------------------------------------------- #
# Reports
# --------------------------------------------------------------------------- #
def report(state, cfg, period="daily", email=None, limit=31):
    where, args = "", []
    if email:
        where, args = "WHERE email = ?", [email]
    rows = state.query("SELECT day, SUM(real_up) ru, SUM(real_down) rd, SUM(extra_up) eu, "
                       "SUM(extra_down) ed FROM usage_hourly %s GROUP BY day ORDER BY day DESC"
                       % where, args)
    if period == "daily":
        out = rows[:limit]
    else:
        buckets = {}
        for r in rows:
            y, m, d = (int(x) for x in r["day"].split("-"))
            if cfg.get("calendar") == "jalali":
                jy, jm, _ = g2j(y, m, d)
                key = "%04d-%02d" % (jy, jm)
            else:
                key = "%04d-%02d" % (y, m)
            b = buckets.setdefault(key, {"day": key, "ru": 0, "rd": 0, "eu": 0, "ed": 0})
            for f in ("ru", "rd", "eu", "ed"):
                b[f] += r[f] or 0
        out = sorted(buckets.values(), key=lambda x: x["day"], reverse=True)[:limit]
    for r in out:
        r["real"] = (r["ru"] or 0) + (r["rd"] or 0)
        r["extra"] = (r["eu"] or 0) + (r["ed"] or 0)
        r["charged"] = r["real"] + r["extra"]
        if period == "daily" and cfg.get("calendar") == "jalali":
            y, m, d = (int(x) for x in r["day"].split("-"))
            r["jalali"] = "%04d/%02d/%02d" % g2j(y, m, d)
    return out


def users_view(engine, state, search=""):
    rt = state.runtime()
    totals = {int(r["traffic_id"]): r for r in state.query("SELECT * FROM user_totals")}
    out = []
    for r in engine.panel_rows():
        email = r["email"] or ""
        if search and search.lower() not in email.lower():
            continue
        k4, src = engine._effective(rt, email)
        t = totals.get(int(r["id"]), {})
        real = (t.get("real_up") or 0) + (t.get("real_down") or 0)
        extra = (t.get("extra_up") or 0) + (t.get("extra_down") or 0)
        used = int(r["up"] or 0) + int(r["down"] or 0)
        total = int(r.get("total") or 0)
        out.append({
            "id": r["id"], "email": email, "enable": bool(r.get("enable", 1)),
            "coef": coef_str(k4), "coef_source": src,
            "override": coef_str(rt["overrides"][email]) if email in rt["overrides"] else None,
            "real": real, "extra": extra, "charged": real + extra,
            "panel_used": used, "panel_total": total,
            "remaining": (total - used) if total > 0 else None,
            "inj_since_reset": r.get("inj_since_reset", 0),
            "last_calc": t.get("last_calc"), "expiry_time": r.get("expiry_time"),
        })
    return out


def service_status(cfg, state, engine=None):
    last = json.loads(state.get("last_cycle", "null") or "null")
    st = {
        "version": VERSION,
        "enabled": state.get("enabled", "1") == "1",
        "global_coef": coef_str(int(state.get("global_coef", str(SCALE)))),
        "overrides": len(state.query("SELECT email FROM user_coef")),
        "interval": cfg.get("interval"),
        "db_type": cfg.get("db_type"),
        "db": cfg.get("db_path") if cfg.get("db_type") == "sqlite" else "postgres",
        "last_cycle": last,
        "last_backup_ts": int(state.get("last_backup_ts", "0") or 0),
        "panel_version": state.get("panel_version", ""),
        "calendar": cfg.get("calendar"),
        "now": time.time(),
    }
    if engine is not None:
        st["uptime"] = int(time.time() - engine.started_at)
        st["cycles_since_start"] = engine.cycle_count
    if last and last.get("ts"):
        lag = time.time() - last["ts"]
        st["healthy"] = last.get("status") == "ok" and lag < max(180, 3 * int(cfg["interval"]))
    else:
        st["healthy"] = False
    today = time.strftime("%Y-%m-%d")
    month = time.strftime("%Y-%m")
    t = state.one("SELECT SUM(real_up+real_down) r, SUM(extra_up+extra_down) e FROM usage_hourly "
                  "WHERE day=?", (today,)) or {}
    m = state.one("SELECT SUM(real_up+real_down) r, SUM(extra_up+extra_down) e FROM usage_hourly "
                  "WHERE substr(day,1,7)=?", (month,)) or {}
    st["today"] = {"real": t.get("r") or 0, "extra": t.get("e") or 0}
    st["month"] = {"real": m.get("r") or 0, "extra": m.get("e") or 0}
    err = state.one("SELECT COUNT(*) n FROM events WHERE level='error' AND ts > ?",
                    (int(time.time()) - 86400,))
    st["errors_24h"] = err["n"] if err else 0
    return st


# --------------------------------------------------------------------------- #
# Web dashboard
# --------------------------------------------------------------------------- #
class WebApp:
    def __init__(self, cfg, state, engine, manager):
        self.cfg, self.state, self.engine, self.manager = cfg, state, engine, manager
        self.sessions = {}
        self.fails = {}
        self.lock = threading.Lock()
        bp = "/" + cfg["web"].get("base_path", "/xcoef/").strip("/") + "/"
        self.base = bp.replace("//", "/")
        with open(os.path.join(APP_DIR, "ui.html"), "r", encoding="utf-8") as f:
            self.html = f.read()

    def new_session(self):
        tok = secrets.token_urlsafe(32)
        with self.lock:
            self.sessions[tok] = time.time() + 3600 * float(self.cfg["web"].get("session_hours", 12))
        return tok

    def valid(self, tok):
        with self.lock:
            exp = self.sessions.get(tok)
            if exp and exp > time.time():
                return True
            self.sessions.pop(tok, None)
            return False

    def too_many(self, ip):
        now = time.time()
        with self.lock:
            lst = [t for t in self.fails.get(ip, []) if now - t < 600]
            self.fails[ip] = lst
            return len(lst) >= 8

    def fail(self, ip):
        with self.lock:
            self.fails.setdefault(ip, []).append(time.time())

    def make_handler(app):
        class H(http.server.BaseHTTPRequestHandler):
            server_version = "XCoef"
            sys_version = ""

            def log_message(self, fmt, *a):
                log.debug("web %s %s", self.client_address[0], fmt % a)

            def _send(self, code, body, ctype="application/json; charset=utf-8", headers=None):
                data = body if isinstance(body, bytes) else (
                    body.encode() if isinstance(body, str) else
                    json.dumps(body, ensure_ascii=False, default=str).encode())
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "no-referrer")
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            def _token(self):
                for part in (self.headers.get("Cookie") or "").split(";"):
                    k, _, v = part.strip().partition("=")
                    if k == "xcoef_session":
                        return v
                return None

            def _authed(self):
                t = self._token()
                return bool(t) and app.valid(t)

            def _body(self):
                n = int(self.headers.get("Content-Length") or 0)
                if n > 65536:
                    raise XCoefError("request too large")
                raw = self.rfile.read(n) if n else b"{}"
                return json.loads(raw.decode() or "{}")

            def _route(self):
                path = urllib.parse.urlparse(self.path).path
                if not path.startswith(app.base) and path + "/" != app.base:
                    return None
                return "/" + path[len(app.base):].lstrip("/")

            def do_GET(self):
                r = self._route()
                if r is None:
                    return self._send(404, b"not found", "text/plain")
                if urllib.parse.urlparse(self.path).path == app.base.rstrip("/"):
                    return self._send(301, b"", "text/plain", {"Location": app.base})
                if r in ("/", ""):
                    html = app.html.replace("__BASE__", app.base).replace("__VERSION__", VERSION)
                    return self._send(200, html, "text/html; charset=utf-8", {
                        "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                                   "script-src 'self' 'unsafe-inline'; img-src 'self' data:"})
                if not r.startswith("/api/"):
                    return self._send(404, b"not found", "text/plain")
                if not self._authed():
                    return self._send(401, {"ok": False, "error": "auth"})
                qs = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(self.path).query))
                try:
                    if r == "/api/status":
                        return self._send(200, {"ok": True, "data": service_status(app.cfg, app.state, app.engine)})
                    if r == "/api/users":
                        return self._send(200, {"ok": True, "data": users_view(app.engine, app.state, qs.get("q", ""))})
                    if r == "/api/overrides":
                        rows = app.state.query("SELECT email, coef, note, updated_at FROM user_coef ORDER BY email")
                        for x in rows:
                            x["coef"] = coef_str(x["coef"])
                        return self._send(200, {"ok": True, "data": rows})
                    if r == "/api/report":
                        return self._send(200, {"ok": True, "data": report(
                            app.state, app.cfg, qs.get("period", "daily"), qs.get("email") or None,
                            int(qs.get("limit", "31")))})
                    if r == "/api/history":
                        return self._send(200, {"ok": True, "data": app.state.query(
                            "SELECT * FROM coef_history ORDER BY id DESC LIMIT 300")})
                    if r == "/api/events":
                        return self._send(200, {"ok": True, "data": app.state.query(
                            "SELECT * FROM events ORDER BY id DESC LIMIT 300")})
                    if r == "/api/cycles":
                        return self._send(200, {"ok": True, "data": app.state.query(
                            "SELECT * FROM cycles ORDER BY ts DESC LIMIT 100")})
                    if r == "/api/backups":
                        return self._send(200, {"ok": True, "data": app.state.query(
                            "SELECT * FROM backups ORDER BY id DESC LIMIT 50")})
                except Exception as e:
                    log.exception("api error")
                    return self._send(500, {"ok": False, "error": str(e)})
                return self._send(404, {"ok": False, "error": "not found"})

            def do_POST(self):
                r = self._route()
                if r is None:
                    return self._send(404, b"not found", "text/plain")
                ip = self.client_address[0]
                if self.headers.get("X-XCoef") != "1":
                    return self._send(403, {"ok": False, "error": "csrf"})
                try:
                    body = self._body()
                except Exception:
                    return self._send(400, {"ok": False, "error": "bad json"})
                if r == "/api/login":
                    if app.too_many(ip):
                        return self._send(429, {"ok": False, "error": "تلاش‌های ناموفق زیاد؛ ۱۰ دقیقه صبر کنید"})
                    w = app.cfg["web"]
                    if hmac.compare_digest(str(body.get("username", "")), str(w.get("username", ""))) \
                            and verify_password(str(body.get("password", "")), w.get("password_hash", "")):
                        tok = app.new_session()
                        secure = "; Secure" if w.get("cert_file") else ""
                        app.state.event("info", "web_login", None, "ip=%s" % ip)
                        return self._send(200, {"ok": True}, headers={
                            "Set-Cookie": "xcoef_session=%s; Path=%s; HttpOnly; SameSite=Strict%s"
                                          % (tok, app.base, secure)})
                    app.fail(ip)
                    app.state.event("warn", "web_login_failed", None, "ip=%s" % ip)
                    time.sleep(1)
                    return self._send(401, {"ok": False, "error": "نام کاربری یا رمز اشتباه است"})
                if not self._authed():
                    return self._send(401, {"ok": False, "error": "auth"})
                actor = "web:%s" % ip
                try:
                    if r == "/api/logout":
                        with app.lock:
                            app.sessions.pop(self._token(), None)
                        return self._send(200, {"ok": True})
                    if r == "/api/global":
                        v = app.manager.set_global(body.get("coef"), actor, "web")
                        return self._send(200, {"ok": True, "data": v})
                    if r == "/api/toggle":
                        v = app.manager.set_enabled(bool(body.get("enabled")), actor, "web")
                        return self._send(200, {"ok": True, "data": v})
                    if r == "/api/user":
                        v = app.manager.set_user(body.get("email"), body.get("coef"),
                                                 body.get("note", ""), actor, "web")
                        return self._send(200, {"ok": True, "data": v})
                    if r == "/api/user/delete":
                        app.manager.unset_user(body.get("email"), actor, "web")
                        return self._send(200, {"ok": True})
                    if r == "/api/run":
                        p = app.engine.run_cycle("manual")
                        return self._send(200, {"ok": True, "data": {"changed": len(p["items"])}})
                    if r == "/api/backup":
                        path = make_backup(app.cfg, app.state, "manual-web")
                        return self._send(200, {"ok": True, "data": path})
                    if r == "/api/refund":
                        make_backup(app.cfg, app.state, "before-refund")
                        return self._send(200, {"ok": True, "data": app.engine.refund(body.get("email"), actor)})
                except XCoefError as e:
                    return self._send(400, {"ok": False, "error": str(e)})
                except Exception as e:
                    log.exception("api error")
                    return self._send(500, {"ok": False, "error": str(e)})
                return self._send(404, {"ok": False, "error": "not found"})
        return H

    def serve_forever(self):
        w = self.cfg["web"]

        class TS(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True
            allow_reuse_address = True
            address_family = __import__("socket").AF_INET6 if ":" in w["host"] else __import__("socket").AF_INET

        srv = TS((w["host"], int(w["port"])), self.make_handler())
        if w.get("cert_file") and w.get("key_file"):
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.load_cert_chain(w["cert_file"], w["key_file"])
            srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
        log.info("web dashboard on %s://%s:%s%s", "https" if w.get("cert_file") else "http",
                 w["host"], w["port"], self.base)
        self.srv = srv
        srv.serve_forever()


# --------------------------------------------------------------------------- #
# Service loop
# --------------------------------------------------------------------------- #
def detect_panel_version(cfg):
    b = cfg.get("panel_bin")
    if b and os.path.exists(b):
        try:
            out = subprocess.run([b, "-v"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 timeout=10).stdout.decode(errors="ignore").strip()
            return out.splitlines()[0][:80] if out else ""
        except Exception:
            return ""
    return ""


def serve(cfg):
    setup_logging(cfg)
    lock_path = os.path.join(cfg.get("lock_dir", "/var/lib/xcoef"), "service.lock")
    with file_lock(lock_path, blocking=False):
        state = StateDB(cfg["state_db"])
        engine = Engine(cfg, state)
        manager = Manager(cfg, state, engine)
        pv = detect_panel_version(cfg)
        if pv:
            state.set("panel_version", pv)
        log.info("XCoef %s starting (panel %s, db=%s)", VERSION, pv or "?", cfg["db_type"])
        state.event("info", "service_start", None, "version %s" % VERSION)

        stop = threading.Event()

        def on_signal(sig, frm):
            log.info("signal %s received, stopping after current cycle", sig)
            stop.set()
        signal.signal(signal.SIGTERM, on_signal)
        signal.signal(signal.SIGINT, on_signal)

        # backup before the very first modification of a session
        try:
            last_b = int(state.get("last_backup_ts", "0") or 0)
            if time.time() - last_b > 3600 * float(cfg.get("backup_interval_hours", 24)):
                make_backup(cfg, state, "auto-start")
        except Exception as e:
            log.error("startup backup failed: %s", e)
            state.event("error", "backup_failed", None, str(e))

        if cfg["web"].get("enabled"):
            if not cfg["web"].get("password_hash"):
                log.error("web dashboard disabled: no password set (run: xcoef passwd)")
            else:
                app = WebApp(cfg, state, engine, manager)
                th = threading.Thread(target=app.serve_forever, daemon=True)
                th.start()

        interval = max(10, int(cfg.get("interval", 60)))
        panel = engine.panel
        watch = None
        if panel.kind == "sqlite" and cfg.get("sync_with_panel_writes", True):
            try:
                watch = panel.connect()
            except Exception:
                watch = None
        next_run = time.time()
        last_prune = 0
        failures = 0
        while not stop.is_set():
            now = time.time()
            if now < next_run:
                stop.wait(min(1.0, next_run - now))
                continue
            # Sync with the panel's own traffic writer: wait (max 15s) for the
            # panel to commit its next batch, then run right after it. This
            # keeps our short write lock away from the panel's writes.
            if watch is not None:
                try:
                    v0 = panel.data_version(watch)
                    deadline = time.time() + 15
                    while not stop.is_set() and time.time() < deadline:
                        if panel.data_version(watch) != v0:
                            stop.wait(0.4)
                            break
                        stop.wait(0.2)
                except Exception:
                    watch = None
            if stop.is_set():
                break
            try:
                engine.run_cycle("scheduled")
                failures = 0
            except Exception as e:
                failures += 1
                log.error("cycle failed (%d in a row): %s", failures, e)
                log.debug(traceback.format_exc())
            delay = interval if failures == 0 else min(300, 10 * (2 ** min(failures, 5)))
            next_run = time.time() + delay
            if time.time() - last_prune > 6 * 3600:
                try:
                    state.prune()
                    last_b = int(state.get("last_backup_ts", "0") or 0)
                    if time.time() - last_b > 3600 * float(cfg.get("backup_interval_hours", 24)):
                        make_backup(cfg, state, "auto-daily")
                except Exception as e:
                    log.error("maintenance failed: %s", e)
                last_prune = time.time()
        state.event("info", "service_stop", None, "")
        log.info("XCoef stopped")


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _ctx(args):
    cfg = load_config(args.config)
    setup_logging(cfg, to_stderr=getattr(args, "verbose", False))
    state = StateDB(cfg["state_db"])
    engine = Engine(cfg, state)
    return cfg, state, engine, Manager(cfg, state, engine)


def _print_table(rows, cols):
    if not rows:
        print("(خالی)")
        return
    widths = [max(len(str(c[0])), *(len(str(r.get(c[1], "") if r.get(c[1]) is not None else "-")) for r in rows))
              for c in cols]
    print("  ".join(str(c[0]).ljust(w) for c, w in zip(cols, widths)))
    print("  ".join("-" * w for w in widths))
    for r in rows:
        print("  ".join(str(r.get(c[1]) if r.get(c[1]) is not None else "-").ljust(w)
                        for c, w in zip(cols, widths)))


def cli(argv=None):
    ap = argparse.ArgumentParser(prog="xcoef", description="XCoef - traffic coefficient for 3X-UI")
    ap.add_argument("--config", default=DEFAULT_CONFIG_PATH)
    ap.add_argument("-v", "--verbose", action="store_true")
    sp = ap.add_subparsers(dest="cmd")
    sp.add_parser("serve", help="run the service (used by systemd)")
    sp.add_parser("status", help="service and system status")
    sp.add_parser("enable", help="enable the coefficient system")
    sp.add_parser("disable", help="disable (traffic counted 1:1, tracking continues)")
    g = sp.add_parser("global", help="show/set global coefficient")
    g.add_argument("value", nargs="?")
    s = sp.add_parser("set", help="set per-user coefficient")
    s.add_argument("email")
    s.add_argument("value")
    s.add_argument("--note", default="")
    u = sp.add_parser("unset", help="remove per-user coefficient")
    u.add_argument("email")
    ls = sp.add_parser("list", help="list users with usage")
    ls.add_argument("--search", default="")
    sp.add_parser("overrides", help="list per-user coefficients")
    r = sp.add_parser("report", help="daily/monthly report")
    r.add_argument("period", nargs="?", default="daily", choices=["daily", "monthly"])
    r.add_argument("--email")
    r.add_argument("--limit", type=int, default=31)
    sp.add_parser("history", help="coefficient change history")
    ev = sp.add_parser("events", help="recent events")
    ev.add_argument("--limit", type=int, default=50)
    sp.add_parser("run-once", help="run one accounting cycle now")
    sp.add_parser("backup", help="backup panel database now")
    rf = sp.add_parser("refund", help="remove extra traffic charged since last reset")
    rf.add_argument("email")
    sp.add_parser("doctor", help="diagnostics")
    pw = sp.add_parser("passwd", help="set dashboard username/password")
    pw.add_argument("--username")
    pw.add_argument("--password")
    sp.add_parser("web-info", help="dashboard URL")
    sp.add_parser("version")
    args = ap.parse_args(argv)

    try:
        if args.cmd == "serve":
            serve(load_config(args.config))
            return 0
        if args.cmd == "version":
            print(VERSION)
            return 0
        if args.cmd == "passwd":
            cfg = load_config(args.config)
            import getpass
            user = args.username or input("username [%s]: " % cfg["web"]["username"]) or cfg["web"]["username"]
            pwd = args.password or getpass.getpass("password: ")
            if len(pwd) < 8:
                raise XCoefError("رمز باید حداقل ۸ کاراکتر باشد")
            cfg["web"]["username"] = user
            cfg["web"]["password_hash"] = hash_password(pwd)
            save_config(cfg)
            print("ذخیره شد. سرویس را ری‌استارت کنید: systemctl restart xcoef")
            return 0
        if args.cmd == "web-info":
            cfg = load_config(args.config)
            w = cfg["web"]
            print("%s://<SERVER-IP>:%s/%s/" % ("https" if w.get("cert_file") else "http",
                                              w["port"], w["base_path"].strip("/")))
            print("username: %s" % w["username"])
            return 0

        cfg, state, engine, mgr = _ctx(args)
        if args.cmd in (None, "status"):
            st = service_status(cfg, state)
            active = subprocess.run(["systemctl", "is-active", "xcoef"], stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL).stdout.decode().strip() \
                if shutil.which("systemctl") else "?"
            lc = st["last_cycle"] or {}
            print("XCoef %s   service: %s   healthy: %s" % (VERSION, active, st["healthy"]))
            print("system: %s   global coef: %s   per-user overrides: %d" % (
                "ENABLED" if st["enabled"] else "DISABLED", st["global_coef"], st["overrides"]))
            print("db: %s (%s)   panel: %s" % (st["db"], st["db_type"], st["panel_version"] or "?"))
            if lc.get("ts"):
                print("last cycle: %s  status=%s  users=%s changed=%s  %sms %s" % (
                    time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(lc["ts"])), lc.get("status"),
                    lc.get("users"), lc.get("changed"), lc.get("duration_ms"), lc.get("error") or ""))
            print("today: real %s  extra %s | month: real %s  extra %s" % (
                human_bytes(st["today"]["real"]), human_bytes(st["today"]["extra"]),
                human_bytes(st["month"]["real"]), human_bytes(st["month"]["extra"])))
            print("errors (24h): %d" % st["errors_24h"])
            return 0
        if args.cmd == "enable":
            mgr.set_enabled(True)
            print("سیستم ضریب فعال شد")
            return 0
        if args.cmd == "disable":
            mgr.set_enabled(False)
            print("سیستم ضریب غیرفعال شد (مصرف ۱:۱ حساب می‌شود)")
            return 0
        if args.cmd == "global":
            if args.value is None:
                print(coef_str(int(state.get("global_coef", str(SCALE)))))
            else:
                print("ضریب عمومی: %s" % mgr.set_global(args.value))
            return 0
        if args.cmd == "set":
            print("ضریب %s: %s" % (args.email, mgr.set_user(args.email, args.value, args.note)))
            return 0
        if args.cmd == "unset":
            mgr.unset_user(args.email)
            print("ضریب اختصاصی %s حذف شد" % args.email)
            return 0
        if args.cmd == "list":
            rows = users_view(engine, state, args.search)
            for x in rows:
                x["real_h"] = human_bytes(x["real"])
                x["charged_h"] = human_bytes(x["charged"])
                x["extra_h"] = human_bytes(x["extra"])
                x["used_h"] = human_bytes(x["panel_used"])
                x["total_h"] = human_bytes(x["panel_total"]) if x["panel_total"] else "∞"
                x["last"] = time.strftime("%m-%d %H:%M", time.localtime(x["last_calc"])) if x["last_calc"] else "-"
                x["k"] = "%s(%s)" % (x["coef"], x["coef_source"][0])
            _print_table(rows, [("email", "email"), ("coef", "k"), ("real", "real_h"),
                                ("charged", "charged_h"), ("extra", "extra_h"),
                                ("panel used", "used_h"), ("quota", "total_h"), ("last calc", "last")])
            return 0
        if args.cmd == "overrides":
            rows = state.query("SELECT email, coef, note, updated_at FROM user_coef ORDER BY email")
            for x in rows:
                x["coef"] = coef_str(x["coef"])
            _print_table(rows, [("email", "email"), ("coef", "coef"), ("note", "note")])
            return 0
        if args.cmd == "report":
            rows = report(state, cfg, args.period, args.email, args.limit)
            for x in rows:
                x["label"] = x.get("jalali") or x["day"]
                x["real_h"] = human_bytes(x["real"])
                x["extra_h"] = human_bytes(x["extra"])
                x["charged_h"] = human_bytes(x["charged"])
            _print_table(rows, [("period", "label"), ("real", "real_h"), ("extra", "extra_h"),
                                ("charged", "charged_h")])
            return 0
        if args.cmd == "history":
            rows = state.query("SELECT * FROM coef_history ORDER BY id DESC LIMIT 100")
            for x in rows:
                x["time"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(x["ts"]))
            _print_table(rows, [("time", "time"), ("scope", "scope"), ("email", "email"),
                                ("old", "old_value"), ("new", "new_value"), ("by", "actor")])
            return 0
        if args.cmd == "events":
            rows = state.query("SELECT * FROM events ORDER BY id DESC LIMIT ?", (args.limit,))
            for x in rows:
                x["time"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(x["ts"]))
            _print_table(rows, [("time", "time"), ("level", "level"), ("kind", "kind"),
                                ("email", "email"), ("detail", "detail")])
            return 0
        if args.cmd == "run-once":
            p = engine.run_cycle("manual-cli")
            print("cycle %s: users=%d changed=%d" % (p["cycle_id"], p["users"], len(p["items"])))
            return 0
        if args.cmd == "backup":
            print(make_backup(cfg, state, "manual-cli"))
            return 0
        if args.cmd == "refund":
            make_backup(cfg, state, "before-refund")
            res = engine.refund(args.email, "cli")
            print("برگشت داده شد: up=%s down=%s" % (human_bytes(res["refunded_up"]),
                                                   human_bytes(res["refunded_down"])))
            return 0
        if args.cmd == "doctor":
            ok = True
            print("config: %s" % cfg["_path"])
            print("state db: %s" % cfg["state_db"])
            try:
                conn = engine.panel.connect()
                cols = engine.panel.check_schema(conn)
                print("[OK] panel db reachable (%s), journal_mode=%s" % (
                    cfg["db_type"], engine.panel.journal_mode(conn)))
                print("[OK] client_traffics columns: %s" % ", ".join(cols))
                n = engine.panel.execute(conn, "SELECT COUNT(*) FROM client_traffics").fetchone()[0]
                print("[OK] clients: %d" % n)
                try:
                    j = engine.panel.execute(conn, "SELECT COUNT(*) FROM xcoef_journal").fetchone()[0]
                    c = engine.panel.execute(conn, "SELECT COUNT(*) FROM xcoef_checkpoint").fetchone()[0]
                    print("[OK] checkpoints: %d, pending journal: %d" % (c, j))
                except Exception:
                    print("[..] xcoef tables not created yet (first cycle creates them)")
                conn.close()
            except Exception as e:
                ok = False
                print("[FAIL] panel db: %s" % e)
            st = service_status(cfg, state)
            print("[%s] last cycle healthy" % ("OK" if st["healthy"] else "WARN"))
            if shutil.which("systemctl"):
                for svc in (cfg.get("panel_service", "x-ui"), "xcoef"):
                    a = subprocess.run(["systemctl", "is-active", svc], stdout=subprocess.PIPE,
                                       stderr=subprocess.DEVNULL).stdout.decode().strip()
                    print("[%s] service %s: %s" % ("OK" if a == "active" else "WARN", svc, a))
            return 0 if ok else 1
        ap.print_help()
        return 1
    except XCoefError as e:
        print("خطا: %s" % e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(cli())
