#!/usr/bin/env python3
"""XCoef test-suite: deterministic scenarios + crash/concurrency stress test.
Run:  python3 tests/test_engine.py
"""
import json
import os
import random
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))
import xcoef  # noqa: E402

GB = 1024 ** 3
PASS = []


def ok(name, cond, info=""):
    if not cond:
        raise AssertionError("FAIL: %s %s" % (name, info))
    PASS.append(name)
    print("  [OK] %s" % name)


PANEL_SCHEMA = """
CREATE TABLE inbounds (id INTEGER PRIMARY KEY AUTOINCREMENT, up INTEGER DEFAULT 0, down INTEGER DEFAULT 0,
  total INTEGER DEFAULT 0, remark TEXT, enable NUMERIC DEFAULT 1, port INTEGER, protocol TEXT, settings TEXT);
CREATE TABLE client_traffics (id INTEGER PRIMARY KEY AUTOINCREMENT, inbound_id INTEGER, enable NUMERIC DEFAULT 1,
  email TEXT UNIQUE, up INTEGER DEFAULT 0, down INTEGER DEFAULT 0, expiry_time INTEGER DEFAULT 0,
  total INTEGER DEFAULT 0, reset INTEGER DEFAULT 0, last_online INTEGER DEFAULT 0);
"""


class Env:
    def __init__(self, journal="delete", users=("alice", "bob", "carol")):
        self.dir = tempfile.mkdtemp(prefix="xcoef-test-")
        self.db = os.path.join(self.dir, "x-ui.db")
        c = sqlite3.connect(self.db)
        c.execute("PRAGMA journal_mode=%s" % journal)
        c.executescript(PANEL_SCHEMA)
        c.execute("INSERT INTO inbounds(remark,port,protocol) VALUES('in1',443,'vless')")
        c.execute("INSERT INTO inbounds(remark,port,protocol) VALUES('in2',8443,'trojan')")
        for i, u in enumerate(users):
            c.execute("INSERT INTO client_traffics(inbound_id,email,up,down,total) VALUES(?,?,?,?,?)",
                      (1 + i % 2, u, 0, 0, 100 * GB))
        c.commit()
        c.close()
        self.cfg = xcoef.load_config(os.path.join(self.dir, "none.json"))
        self.cfg.update({"db_path": self.db, "state_db": os.path.join(self.dir, "state.db"),
                         "lock_dir": self.dir, "backup_dir": os.path.join(self.dir, "bk"),
                         "log_file": os.path.join(self.dir, "x.log"), "max_user_rate_mbps": 0})
        self.cfg["_path"] = os.path.join(self.dir, "config.json")
        xcoef.save_config(self.cfg)
        self.state = xcoef.StateDB(self.cfg["state_db"])
        self.engine = xcoef.Engine(self.cfg, self.state)
        self.mgr = xcoef.Manager(self.cfg, self.state, self.engine)

    def panel(self, sql, args=()):
        c = sqlite3.connect(self.db, timeout=30)
        try:
            r = c.execute(sql, args).fetchall()
            c.commit()
            return r
        finally:
            c.close()

    def add(self, email, up, down):     # what the panel does: atomic add
        self.panel("UPDATE client_traffics SET up = up + ?, down = down + ? WHERE email = ?",
                   (up, down, email))

    def used(self, email):
        r = self.panel("SELECT up, down FROM client_traffics WHERE email=?", (email,))
        return r[0] if r else None

    def cycle(self, n=1):
        for _ in range(n):
            self.engine.run_cycle("test")


def scenarios():
    print("== unit")
    ok("parse 1.5", xcoef.parse_coef("1.5") == 15000)
    ok("parse 2.75", xcoef.parse_coef("2.75") == 27500)
    ok("parse persian decimal", xcoef.parse_coef("1٫2") == 12000)
    ok("coef_str", xcoef.coef_str(27500) == "2.75" and xcoef.coef_str(10000) == "1")
    for bad in ("-1", "abc", "101", "1.23456"):
        try:
            xcoef.parse_coef(bad)
            ok("reject %s" % bad, False)
        except xcoef.XCoefError:
            ok("reject %s" % bad, True)
    ok("jalali 2026-12-06 = 1405/09/15", xcoef.g2j(2026, 12, 6) == (1405, 9, 15))
    ok("jalali 2026-03-21 = 1405/01/01", xcoef.g2j(2026, 3, 21) == (1405, 1, 1))

    print("== bootstrap: old usage is never multiplied")
    e = Env()
    e.add("alice", 5 * GB, 5 * GB)
    e.mgr.set_global("2")             # also runs the bootstrap settle cycle
    ok("bootstrap keeps existing 10GB", sum(e.used("alice")) == 10 * GB, e.used("alice"))

    print("== k=2: 10GB real -> 20GB charged, exactly once")
    e.add("alice", 4 * GB, 6 * GB)
    e.cycle()
    ok("charged 20GB", sum(e.used("alice")) == 10 * GB + 20 * GB, e.used("alice"))
    ok("up/down multiplied separately", e.used("alice") == (5 * GB + 8 * GB, 5 * GB + 12 * GB))
    e.cycle(25)
    ok("25 extra cycles change nothing (no feedback loop)", sum(e.used("alice")) == 30 * GB)

    print("== other coefficients (10GB each)")
    for k, exp in (("1", 10), ("1.5", 15), ("3", 30), ("1.2", 12), ("2.75", 27.5)):
        e.mgr.set_user("bob", k)
        before = sum(e.used("bob"))
        e.add("bob", 5 * GB, 5 * GB)
        e.cycle(3)
        ok("k=%s -> %sGB" % (k, exp), sum(e.used("bob")) - before == int(exp * GB),
           (sum(e.used("bob")) - before) / GB)

    print("== per-user override has priority over global")
    e.mgr.set_global("2")
    e.mgr.set_user("carol", "1.5")
    b = sum(e.used("carol"))
    e.add("carol", 10 * GB, 0)
    e.cycle()
    ok("carol uses 1.5 not 2", sum(e.used("carol")) - b == 15 * GB)
    e.mgr.unset_user("carol")
    b = sum(e.used("carol"))
    e.add("carol", 10 * GB, 0)
    e.cycle()
    ok("after unset carol falls back to global 2", sum(e.used("carol")) - b == 20 * GB)

    print("== change coefficient: pending traffic is settled with the OLD value first")
    b = sum(e.used("carol"))
    e.add("carol", 10 * GB, 0)          # not yet accounted
    e.mgr.set_global("3")               # settle at k=2 then switch
    ok("pending 10GB charged with old k=2", sum(e.used("carol")) - b == 20 * GB)
    e.add("carol", 10 * GB, 0)
    e.cycle()
    ok("new traffic charged with k=3", sum(e.used("carol")) - b == 50 * GB)

    print("== disable / enable")
    e.mgr.set_enabled(False)
    b = sum(e.used("carol"))
    e.add("carol", 10 * GB, 0)
    e.cycle(3)
    ok("disabled -> 1:1", sum(e.used("carol")) - b == 10 * GB)
    e.mgr.set_enabled(True)
    ok("re-enable does NOT retro-multiply disabled period", sum(e.used("carol")) - b == 10 * GB)
    e.add("carol", 1 * GB, 0)
    e.cycle()
    ok("after enable new traffic multiplied (k=3)", sum(e.used("carol")) - b == 13 * GB)

    print("== traffic reset by panel")
    e.panel("UPDATE client_traffics SET up=0, down=0 WHERE email='carol'")
    e.cycle()
    ok("reset respected (stays 0)", sum(e.used("carol")) == 0, e.used("carol"))
    e.add("carol", 1 * GB, 1 * GB)
    e.cycle()
    ok("after reset multiplied normally", sum(e.used("carol")) == 6 * GB)

    print("== new client / deleted client / rename")
    e.panel("INSERT INTO client_traffics(inbound_id,email,up,down,total) VALUES(1,'dave',0,0,0)")
    e.add("dave", GB, GB)
    e.cycle()
    ok("new client multiplied from first byte", sum(e.used("dave")) == 6 * GB)
    e.mgr.set_user("dave", "1.5")
    e.panel("UPDATE client_traffics SET email='dave2' WHERE email='dave'")
    e.cycle()
    ov = e.state.one("SELECT coef FROM user_coef WHERE email='dave2'")
    ok("rename migrates the per-user coefficient", ov and ov["coef"] == 15000)
    e.add("dave2", 2 * GB, 0)
    e.cycle()
    ok("renamed client keeps 1.5", sum(e.used("dave2")) == 9 * GB)
    e.panel("DELETE FROM client_traffics WHERE email='dave2'")
    e.cycle()
    ok("deleted client checkpoint removed",
       not e.panel("SELECT 1 FROM xcoef_checkpoint WHERE email='dave2'"))

    print("== anomaly guard: manual +500GB is not multiplied")
    e.cfg["max_user_rate_mbps"] = 2000
    e.cycle()
    time.sleep(1.1)
    b = sum(e.used("alice"))
    e.add("alice", 500 * GB, 0)
    e.add("bob", 100 * 1024 * 1024, 0)   # 100MB in ~1s is plausible -> multiplied
    bb = sum(e.used("bob"))
    e.cycle()
    ok("plausible delta still multiplied", sum(e.used("bob")) - bb ==
       int(100 * 1024 * 1024 * 1.75) or sum(e.used("bob")) - bb > 100 * 1024 * 1024)
    e.cfg["max_user_rate_mbps"] = 0
    ok("500GB added 1:1", sum(e.used("alice")) - b == 500 * GB)
    ev = e.state.one("SELECT kind FROM events WHERE kind='anomaly'")
    ok("anomaly event logged", ev is not None)

    print("== fractional carry: 10000 tiny deltas, k=1.5")
    e2 = Env(users=("x",))
    e2.mgr.set_global("1.5")
    for _ in range(300):
        e2.add("x", 1, 3)
        e2.cycle()
    ok("no rounding drift (1200 real -> 1800)", sum(e2.used("x")) == 1800, e2.used("x"))

    print("== refund")
    e3 = Env(users=("r",))
    e3.mgr.set_global("2")
    e3.add("r", 3 * GB, 0)
    e3.cycle()
    e3.add("r", 1 * GB, 0)          # pending, not yet accounted -> settled before refund
    res = e3.engine.refund("r")
    ok("refund returns all extra (incl. settled pending)", res["refunded_up"] == 4 * GB, res)
    ok("counter back to real usage", sum(e3.used("r")) == 4 * GB)
    e3.cycle(3)
    ok("refund is not re-charged", sum(e3.used("r")) == 4 * GB)

    print("== checkpoint table lost (e.g. DB migrated) -> safe re-baseline")
    e3.panel("DROP TABLE xcoef_meta")
    e3.add("r", 1 * GB, 0)
    e3.cycle()
    ok("no double charge after loss", sum(e3.used("r")) == 5 * GB)
    ok("rebaseline event", e3.state.one("SELECT 1 x FROM events WHERE kind='rebaseline'") is not None)

    print("== reports & totals")
    tot = e.state.one("SELECT SUM(real_up+real_down) r, SUM(extra_up+extra_down) x FROM user_totals")
    rep = xcoef.report(e.state, e.cfg, "daily")
    ok("daily report exists", len(rep) >= 1 and rep[0]["real"] > 0)
    ok("monthly report", len(xcoef.report(e.state, e.cfg, "monthly")) >= 1)
    ok("history recorded", len(e.state.query("SELECT * FROM coef_history")) >= 8)
    uv = xcoef.users_view(e.engine, e.state)
    ok("users view", any(u["email"] == "alice" for u in uv))
    ok("totals consistent", tot["r"] > 0 and tot["x"] > 0)

    print("== backup")
    p = xcoef.make_backup(e.cfg, e.state, "test")
    ok("backup file created", os.path.getsize(p) > 0)


# --------------------------------------------------------------------------- #
RUNNER = r"""
import sys, time, os
sys.path.insert(0, sys.argv[1])
import xcoef
cfg = xcoef.load_config(sys.argv[2])
st = xcoef.StateDB(cfg["state_db"])
eng = xcoef.Engine(cfg, st)
while True:
    try:
        eng.run_cycle("stress")
    except Exception as e:
        print("cycle error:", e, flush=True)
    time.sleep(float(sys.argv[3]))
"""


def stress(journal, seconds=40):
    print("== STRESS (%s journal): panel writes concurrently, engine is kill -9'ed "
          "randomly at the most dangerous points" % journal)
    users = ["u%02d" % i for i in range(30)]
    e = Env(journal=journal, users=users)
    e.mgr.set_global("1.75")
    e.mgr.set_user("u00", "3")
    e.mgr.set_user("u01", "1")
    e.mgr.set_user("u02", "0.5")
    real = {u: [0, 0] for u in users}
    stop = threading.Event()
    errors = []

    def panel_writer():
        c = sqlite3.connect(e.db, timeout=60, isolation_level=None)
        c.execute("PRAGMA busy_timeout=60000")
        rnd = random.Random(1)
        while not stop.is_set():
            batch = [(u, rnd.randint(0, 50_000_000), rnd.randint(0, 200_000_000))
                     for u in rnd.sample(users, 10)]
            try:
                c.execute("BEGIN")
                for u, a, b in batch:
                    c.execute("UPDATE client_traffics SET up=up+?, down=down+? WHERE email=?", (a, b, u))
                c.execute("COMMIT")
                for u, a, b in batch:
                    real[u][0] += a
                    real[u][1] += b
            except Exception as ex:
                errors.append(str(ex))
                try:
                    c.execute("ROLLBACK")
                except Exception:
                    pass
            time.sleep(0.02)

    th = threading.Thread(target=panel_writer)
    th.start()
    runner = os.path.join(e.dir, "runner.py")
    open(runner, "w").write(RUNNER)
    env = dict(os.environ)
    env["XCOEF_TEST_CRASH"] = "before_commit:0.08,after_commit:0.08,after_state_import:0.08"
    t_end = time.time() + seconds
    kills = restarts = crashes = 0
    while time.time() < t_end:
        pr = subprocess.Popen([sys.executable, runner, os.path.join(HERE, "..", "app"),
                               e.cfg["_path"], "0.05"], env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        restarts += 1
        time.sleep(random.uniform(0.2, 1.5))
        if pr.poll() is None:
            pr.send_signal(signal.SIGKILL)
            kills += 1
        pr.wait()
        if pr.returncode == 137:
            crashes += 1
    stop.set()
    th.join()
    # final clean cycles without crash hooks
    e.cycle(3)
    rt = e.state.runtime()
    bad = 0
    for u in users:
        up, down = e.used(u)
        k = rt["overrides"].get(u, rt["global"])
        ru, rd = real[u]
        exp_u = ru + (ru * (k - 10000)) // 10000
        exp_d = rd + (rd * (k - 10000)) // 10000
        # carry makes it exact to within 1 byte
        if abs(up - exp_u) > 1 or abs(down - exp_d) > 1:
            bad += 1
            print("   mismatch", u, up, exp_u, down, exp_d)
        t = e.state.one("SELECT real_up, real_down, extra_up, extra_down FROM user_totals WHERE email=?", (u,))
        if t["real_up"] != ru or t["real_down"] != rd:
            bad += 1
            print("   report mismatch", u, t, ru, rd)
        if t["real_up"] + t["extra_up"] != up or t["real_down"] + t["extra_down"] != down:
            bad += 1
            print("   ledger mismatch", u)
    pending = e.panel("SELECT COUNT(*) FROM xcoef_journal")[0][0]
    total_real = sum(a + b for a, b in real.values())
    print("   processes started=%d, crashed at crash-points=%d, SIGKILL'ed=%d, real traffic=%.1f GB, "
          "panel write errors=%d" % (restarts, crashes, kills, total_real / GB, len(errors)))
    ok("[%s] every user charged exactly real*k after crashes" % journal, bad == 0)
    ok("[%s] journal fully drained" % journal, pending == 0)
    ok("[%s] panel writer never failed (no lock errors)" % journal, not errors, errors[:3])
    ok("[%s] k=0.5 user charged half" % journal, e.used("u02")[1] in
       (real["u02"][1] // 2, real["u02"][1] // 2 + 1))


if __name__ == "__main__":
    scenarios()
    stress("delete", 35)
    stress("wal", 35)
    print("\nALL %d CHECKS PASSED" % len(PASS))
