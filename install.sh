#!/usr/bin/env bash
# XCoef installer / updater / uninstaller for 3X-UI (Sanaei panel)
#   install : bash <(curl -Ls https://raw.githubusercontent.com/Arshia988/Xcoef/main/install.sh)
#   version : XCOEF_VERSION=v1.0.0 bash <(curl -Ls .../install.sh)   (default: latest release)
#   update  : xcoef update        (or: bash install.sh update)
#   remove  : xcoef uninstall     (or: bash install.sh uninstall)
# Non-interactive example:
#   bash install.sh install --yes --coef 1.5 --port 2097 --user admin --pass 'S3cret-Pass'
set -Eeuo pipefail

XCOEF_SLUG="${XCOEF_SLUG:-Arshia988/Xcoef}"          # <owner>/<repo> on GitHub
XCOEF_REPO="https://github.com/$XCOEF_SLUG"
XCOEF_BRANCH="${XCOEF_BRANCH:-main}"
XCOEF_VERSION="${XCOEF_VERSION:-}"                          # e.g. v1.0.0 (empty = latest release)
# XCOEF_PREFIX is only for testing in a sandbox (default: real system paths)
P="${XCOEF_PREFIX:-}"
APP_DIR=$P/opt/xcoef
CONF_DIR=$P/etc/xcoef
CONF=$CONF_DIR/config.json
DATA_DIR=$P/var/lib/xcoef
LOG_DIR=$P/var/log/xcoef
BIN=$P/usr/local/bin/xcoef
UNIT=$P/etc/systemd/system/xcoef.service
export XCOEF_CONFIG="$CONF"

red(){ printf '\033[31m%s\033[0m\n' "$*"; }
grn(){ printf '\033[32m%s\033[0m\n' "$*"; }
ylw(){ printf '\033[33m%s\033[0m\n' "$*"; }
blu(){ printf '\033[36m%s\033[0m\n' "$*"; }
die(){ red "✖ $*"; exit 1; }
trap 'red "خطا در خط $LINENO. نصب متوقف شد؛ هیچ تغییری روی کاربران پنل اعمال نشده است."' ERR

ACTION="${1:-install}"; [[ $# -gt 0 ]] && shift || true
YES=0; COEF=""; PORT=""; WUSER=""; WPASS=""; DBPATH=""; NOWEB=0; FORCE=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --yes|-y) YES=1;;
    --coef) COEF="$2"; shift;;
    --port) PORT="$2"; shift;;
    --user) WUSER="$2"; shift;;
    --pass) WPASS="$2"; shift;;
    --db) DBPATH="$2"; shift;;
    --no-web) NOWEB=1;;
    --force) FORCE=1;;
    --version) XCOEF_VERSION="$2"; shift;;
    *) die "گزینه ناشناخته: $1";;
  esac; shift
done

ask(){ # ask "question" default -> REPLY
  local q="$1" d="${2:-}"
  if [[ $YES -eq 1 ]]; then REPLY="$d"; return; fi
  read -r -p "$q ${d:+[$d]} : " REPLY </dev/tty || true
  REPLY="${REPLY:-$d}"
}
confirm(){ ask "$1 (y/n)" "${2:-y}"; [[ "$REPLY" =~ ^[Yy] ]]; }

need_root(){ [[ $EUID -eq 0 || -n "$P" ]] || die "این اسکریپت باید با root اجرا شود (sudo -i)"; }

check_os(){
  [[ -f /etc/os-release ]] && . /etc/os-release || true
  case "${ID:-}" in
    ubuntu|debian) blu "سیستم‌عامل: ${PRETTY_NAME:-$ID}";;
    *) ylw "سیستم‌عامل ${PRETTY_NAME:-نامشخص} رسماً تست نشده (Ubuntu/Debian پیشنهاد می‌شود)";;
  esac
  command -v systemctl >/dev/null || die "systemd لازم است"
}

install_deps(){
  local pkgs=()
  command -v python3 >/dev/null || pkgs+=(python3)
  command -v curl >/dev/null || pkgs+=(curl ca-certificates)
  command -v tar >/dev/null || pkgs+=(tar)
  command -v sqlite3 >/dev/null || pkgs+=(sqlite3)
  if [[ "${DB_TYPE:-sqlite}" == "postgres" ]]; then
    python3 -c 'import psycopg2' 2>/dev/null || pkgs+=(python3-psycopg2)
    command -v pg_dump >/dev/null || pkgs+=(postgresql-client)
  fi
  if [[ ${#pkgs[@]} -gt 0 ]]; then
    blu "نصب پیش‌نیازها: ${pkgs[*]}"
    if command -v apt-get >/dev/null; then
      DEBIAN_FRONTEND=noninteractive apt-get update -qq
      DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${pkgs[@]}" >/dev/null
    else
      die "apt-get پیدا نشد؛ این بسته‌ها را دستی نصب کنید: ${pkgs[*]}"
    fi
  fi
  python3 - <<'EOF' || die "Python 3.8+ با ماژول sqlite3 لازم است"
import sys, sqlite3
assert sys.version_info >= (3, 8), sys.version
EOF
  grn "✔ پیش‌نیازها آماده است ($(python3 --version 2>&1))"
}

detect_panel(){
  PANEL_BIN=$P/usr/local/x-ui/x-ui
  PANEL_VER="?"
  if [[ -x $PANEL_BIN ]]; then
    PANEL_VER="$($PANEL_BIN -v 2>/dev/null | head -n1 || true)"
    grn "✔ پنل 3X-UI پیدا شد: $PANEL_BIN  نسخه: ${PANEL_VER:-?}"
  else
    ylw "باینری پنل در $PANEL_BIN پیدا نشد (نصب Docker یا مسیر غیراستاندارد؟)"
  fi
  DB_TYPE=sqlite; DB_DSN=""; local folder=$P/etc/x-ui
  if [[ -f $P/etc/default/x-ui ]]; then
    # shellcheck disable=SC1091
    set +u; . $P/etc/default/x-ui; set -u
    DB_TYPE="${XUI_DB_TYPE:-sqlite}"; DB_DSN="${XUI_DB_DSN:-}"; folder="${XUI_DB_FOLDER:-$P/etc/x-ui}"
  fi
  [[ -n "$DBPATH" ]] && { DB_TYPE=sqlite; folder="$(dirname "$DBPATH")"; }
  DB_FILE="${DBPATH:-$folder/x-ui.db}"
  if [[ "$DB_TYPE" == "postgres" ]]; then
    [[ -n "$DB_DSN" ]] || die "XUI_DB_TYPE=postgres ولی XUI_DB_DSN خالی است"
    grn "✔ دیتابیس پنل: PostgreSQL"
  else
    if [[ ! -f "$DB_FILE" ]]; then
      ask "مسیر فایل دیتابیس پنل (x-ui.db) را وارد کنید" "/etc/x-ui/x-ui.db"
      DB_FILE="$REPLY"
    fi
    [[ -f "$DB_FILE" ]] || die "دیتابیس پنل پیدا نشد: $DB_FILE"
    grn "✔ دیتابیس پنل: $DB_FILE (SQLite)"
  fi
  systemctl is-active --quiet x-ui && grn "✔ سرویس x-ui فعال است" || ylw "سرویس x-ui فعال نیست"
}

check_schema(){
  blu "بررسی ساختار دیتابیس پنل..."
  DB_TYPE="$DB_TYPE" DB_FILE="$DB_FILE" DB_DSN="$DB_DSN" python3 - <<'EOF'
import os, sys, sqlite3
t = os.environ["DB_TYPE"]
if t == "sqlite":
    c = sqlite3.connect("file:%s?mode=ro" % os.environ["DB_FILE"], uri=True, timeout=30)
    cols = [r[1] for r in c.execute("PRAGMA table_info(client_traffics)")]
    n = c.execute("SELECT COUNT(*) FROM client_traffics").fetchone()[0] if cols else 0
    tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    mode = c.execute("PRAGMA journal_mode").fetchone()[0]
else:
    import psycopg2
    c = psycopg2.connect(os.environ["DB_DSN"]); cur = c.cursor()
    cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name='client_traffics'")
    cols = [r[0] for r in cur.fetchall()]
    cur.execute("SELECT COUNT(*) FROM client_traffics"); n = cur.fetchone()[0]
    cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema='public'")
    tables = [r[0] for r in cur.fetchall()]; mode = "postgres"
missing = {"id", "email", "up", "down"} - set(cols)
if not cols or missing:
    print("  client_traffics columns: %s  missing: %s" % (cols, sorted(missing)))
    sys.exit(3)
print("  ✔ client_traffics OK (%d کاربر) ستون‌ها: %s" % (n, ", ".join(cols)))
print("  journal_mode: %s | جداول: %d" % (mode, len(tables)))
if "nodes" in tables:
    print("  ⓘ پنل دارای قابلیت Multi-Node است. XCoef را فقط روی پنل Master نصب کنید.")
EOF
}

resolve_ref(){
  # explicit version > latest GitHub release > branch
  if [[ -n "$XCOEF_VERSION" ]]; then
    REF="tags/$XCOEF_VERSION"; REF_LABEL="نسخه $XCOEF_VERSION"; return
  fi
  local tag
  tag="$(curl -fsSL --max-time 15 -H 'Accept: application/vnd.github+json' \
        "https://api.github.com/repos/$XCOEF_SLUG/releases/latest" 2>/dev/null \
        | python3 -c 'import sys,json; print(json.load(sys.stdin).get("tag_name",""))' 2>/dev/null || true)"
  if [[ -n "$tag" ]]; then
    REF="tags/$tag"; REF_LABEL="آخرین Release ($tag)"
  else
    REF="heads/$XCOEF_BRANCH"; REF_LABEL="شاخه $XCOEF_BRANCH (Release پیدا نشد)"
  fi
}

local_src(){
  local here; here="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || echo /nonexistent)"
  [[ -f "$here/app/xcoef.py" && -f "$here/app/ui.html" ]] && echo "$here" || true
}

check_repo(){
  if [[ -z "$(local_src)" && "$XCOEF_SLUG" == YOUR_GITHUB_USER/* ]]; then
    die "آدرس ریپو تنظیم نشده؛ در ریپو scripts/set-repo.sh <user> را اجرا کنید یا XCOEF_SLUG=owner/repo بدهید"
  fi
}

fetch_source(){
  SRC="$(local_src)"
  if [[ -n "$SRC" ]]; then
    blu "استفاده از سورس محلی: $SRC"; return
  fi
  local tmp; tmp="$(mktemp -d)"
  resolve_ref
  blu "دریافت $REF_LABEL از $XCOEF_REPO ..."
  curl -fsSL --retry 3 "$XCOEF_REPO/archive/refs/$REF.tar.gz" -o "$tmp/src.tgz" \
    || die "دانلود سورس ناموفق بود ($XCOEF_REPO/archive/refs/$REF.tar.gz)"
  tar -xzf "$tmp/src.tgz" -C "$tmp"
  SRC="$(find "$tmp" -maxdepth 2 -type f -name install.sh -path '*/install.sh' -printf '%h\n' | head -n1)"
  [[ -f "$SRC/app/xcoef.py" ]] || die "ساختار سورس دانلودشده نامعتبر است"
}

copy_app(){
  python3 -m py_compile "$SRC/app/xcoef.py" || die "فایل xcoef.py معیوب است"
  mkdir -p "$APP_DIR" "$CONF_DIR" "$DATA_DIR" "$LOG_DIR"
  chmod 700 "$CONF_DIR" "$DATA_DIR"
  local stage; stage="$(mktemp -d "$APP_DIR.new.XXXX")"
  cp "$SRC/app/xcoef.py" "$SRC/app/ui.html" "$stage/"
  cp "$SRC/install.sh" "$stage/install.sh"
  [[ -f "$SRC/README.md" ]] && cp "$SRC/README.md" "$stage/" || true
  if [[ -d "$APP_DIR" && -f "$APP_DIR/xcoef.py" ]]; then
    rm -rf "$APP_DIR.prev"; cp -a "$APP_DIR" "$APP_DIR.prev"
  fi
  cp -a "$stage/." "$APP_DIR/"; rm -rf "$stage"
  chmod 755 "$APP_DIR/xcoef.py" "$APP_DIR/install.sh"
  mkdir -p "$(dirname "$BIN")"
  cat > "$BIN" <<EOF
#!/usr/bin/env bash
export XCOEF_CONFIG="$CONF"
export XCOEF_SLUG="\${XCOEF_SLUG:-$XCOEF_SLUG}"
case "\${1:-}" in
  update|uninstall) exec bash $APP_DIR/install.sh "\$@";;
  logs) exec journalctl -u xcoef -n "\${2:-200}" -f;;
  restart) exec systemctl restart xcoef;;
esac
exec /usr/bin/env python3 $APP_DIR/xcoef.py "\$@"
EOF
  chmod 755 "$BIN"
}

free_port(){
  python3 - <<'EOF'
import random, socket
for _ in range(200):
    p = random.randint(20000, 60000)
    s = socket.socket()
    try:
        s.bind(("0.0.0.0", p)); print(p); break
    except OSError: pass
    finally: s.close()
EOF
}

write_config(){
  local cert="" key=""
  if [[ "$DB_TYPE" == "sqlite" ]]; then
    read -r cert key < <(python3 - "$DB_FILE" <<'EOF'
import sqlite3, sys, os
try:
    c = sqlite3.connect("file:%s?mode=ro" % sys.argv[1], uri=True)
    d = dict(c.execute("SELECT key, value FROM settings WHERE key IN ('webCertFile','webKeyFile')").fetchall())
    cf, kf = d.get("webCertFile", ""), d.get("webKeyFile", "")
    print(cf if os.path.isfile(cf) else "-", kf if os.path.isfile(kf) else "-")
except Exception:
    print("- -")
EOF
)
    [[ "$cert" == "-" ]] && cert=""; [[ "$key" == "-" ]] && key=""
  fi
  [[ -n "$cert" ]] && grn "✔ گواهی SSL پنل پیدا شد و برای داشبورد استفاده می‌شود"
  local webon=true; [[ $NOWEB -eq 1 ]] && webon=false
  [[ -z "$PORT" ]] && { ask "پورت داشبورد وب XCoef" "$(free_port)"; PORT="$REPLY"; }
  [[ -z "$WUSER" ]] && { ask "نام کاربری داشبورد" "admin"; WUSER="$REPLY"; }
  if [[ -z "$WPASS" ]]; then
    local gen; gen="$(python3 -c 'import secrets;print(secrets.token_urlsafe(12))')"
    ask "رمز داشبورد (حداقل ۸ کاراکتر)" "$gen"; WPASS="$REPLY"
  fi
  [[ ${#WPASS} -ge 8 ]] || die "رمز باید حداقل ۸ کاراکتر باشد"
  BASEPATH="$(python3 -c 'import secrets;print(secrets.token_hex(6))')"
  CONF="$CONF" DB_TYPE="$DB_TYPE" DB_FILE="$DB_FILE" DB_DSN="$DB_DSN" PORT="$PORT" WUSER="$WUSER" \
  WPASS="$WPASS" BASEPATH="$BASEPATH" CERT="$cert" KEY="$key" WEBON="$webon" PANEL_BIN="$PANEL_BIN" \
  APP_DIR="$APP_DIR" DATA_DIR="$DATA_DIR" LOG_DIR="$LOG_DIR" \
  python3 - <<'EOF'
import json, os, sys
e = os.environ
sys.path.insert(0, e["APP_DIR"])
import xcoef
cfg = json.loads(json.dumps(xcoef.DEFAULT_CONFIG))
cfg.update({"db_type": e["DB_TYPE"], "db_path": e["DB_FILE"], "db_dsn": e["DB_DSN"],
            "panel_bin": e["PANEL_BIN"], "state_db": e["DATA_DIR"] + "/state.db",
            "lock_dir": e["DATA_DIR"], "backup_dir": e["DATA_DIR"] + "/backups",
            "log_file": e["LOG_DIR"] + "/xcoef.log"})
cfg["web"].update({"enabled": e["WEBON"] == "true", "port": int(e["PORT"]),
                   "base_path": "/%s/" % e["BASEPATH"], "username": e["WUSER"],
                   "password_hash": xcoef.hash_password(e["WPASS"]),
                   "cert_file": e["CERT"], "key_file": e["KEY"]})
cfg["_path"] = e["CONF"]
xcoef.save_config(cfg)
EOF
  chmod 600 "$CONF"
}

write_unit(){
  mkdir -p "$(dirname "$UNIT")"
  cat > "$UNIT" <<EOF
[Unit]
Description=XCoef - traffic coefficient manager for 3X-UI
Documentation=$XCOEF_REPO
After=network-online.target x-ui.service
Wants=network-online.target

[Service]
Type=simple
ExecStart=/usr/bin/env python3 $APP_DIR/xcoef.py --config $CONF serve
Restart=always
RestartSec=5
TimeoutStopSec=30
KillSignal=SIGTERM
Nice=5
NoNewPrivileges=true
PrivateTmp=true
ProtectHome=true
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
}

do_install(){
  need_root; check_repo; check_os
  blu "════════ نصب XCoef (ضریب مصرف برای 3X-UI) ════════"
  detect_panel
  install_deps
  check_schema || die "ساختار دیتابیس پنل با XCoef سازگار نیست (client_traffics)"
  fetch_source
  local fresh=1; [[ -f "$CONF" ]] && fresh=0
  copy_app
  if [[ $fresh -eq 1 ]]; then
    write_config
  else
    ylw "تنظیمات قبلی ($CONF) حفظ شد"
  fi
  blu "تهیه نسخه پشتیبان از دیتابیس پنل قبل از هر تغییری..."
  "$BIN" backup || die "پشتیبان‌گیری ناموفق بود؛ نصب متوقف شد"
  [[ -n "${PANEL_VER:-}" ]] && APP_DIR="$APP_DIR" python3 - "$PANEL_VER" <<'EOF' || true
import sys, os; sys.path.insert(0, os.environ["APP_DIR"]); import xcoef
cfg = xcoef.load_config(); st = xcoef.StateDB(cfg["state_db"]); st.set("panel_version", sys.argv[1])
EOF
  if [[ $fresh -eq 1 ]]; then
    [[ -z "$COEF" ]] && { ask "ضریب عمومی اولیه (1 = بدون تغییر، مثلاً 1.5 یا 2)" "1"; COEF="$REPLY"; }
    # first cycle = bootstrap: current usage of all users becomes the baseline
    # (old traffic is NEVER multiplied), then the global coefficient is stored.
    "$BIN" global "$COEF" >/dev/null || die "ضریب نامعتبر: $COEF"
    grn "✔ نقطه شروع (Baseline) برای همه کاربران ثبت شد؛ ضریب عمومی: $COEF"
  fi
  write_unit
  systemctl enable --now xcoef >/dev/null 2>&1
  sleep 2
  systemctl is-active --quiet xcoef && grn "✔ سرویس xcoef فعال است" || { red "سرویس اجرا نشد:"; journalctl -u xcoef -n 30 --no-pager; exit 1; }
  if [[ $fresh -eq 1 && $NOWEB -eq 0 ]] && command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
    confirm "پورت $PORT در فایروال (ufw) باز شود؟" y && ufw allow "$PORT"/tcp >/dev/null || true
  fi
  local ip; ip="$(curl -fs4 --max-time 5 https://api.ipify.org 2>/dev/null || hostname -I | awk '{print $1}')"
  echo
  grn "════════ نصب کامل شد ════════"
  if [[ $fresh -eq 1 && $NOWEB -eq 0 ]]; then
    local proto=http; grep -q '"cert_file": "/' "$CONF" && proto=https
    echo "  داشبورد : $proto://$ip:$PORT/$BASEPATH/"
    echo "  کاربر   : $WUSER"
    echo "  رمز     : $WPASS"
    ylw "  این اطلاعات را یادداشت کنید (نمایش مجدد آدرس: xcoef web-info | تغییر رمز: xcoef passwd)"
  fi
  echo "  دستورات : xcoef status | xcoef list | xcoef global 1.5 | xcoef set <email> 2"
  echo "            xcoef report daily|monthly | xcoef history | xcoef doctor | xcoef logs"
  echo "            xcoef update | xcoef uninstall"
}

do_update(){
  need_root
  [[ -f "$APP_DIR/xcoef.py" ]] || die "XCoef نصب نیست"
  check_repo
  local old; old="$(python3 "$APP_DIR/xcoef.py" version 2>/dev/null || echo ?)"
  fetch_source
  local new; new="$(python3 "$SRC/app/xcoef.py" version 2>/dev/null || echo ?)"
  blu "نسخه فعلی: $old  →  نسخه موجود: $new"
  if [[ "$old" == "$new" && $FORCE -eq 0 ]]; then
    grn "✔ شما آخرین نسخه را دارید (برای نصب مجدد: xcoef update --force)"; return
  fi
  "$BIN" backup >/dev/null 2>&1 || ylw "پشتیبان‌گیری پیش از آپدیت ناموفق بود"
  copy_app
  write_unit
  systemctl restart xcoef
  sleep 2
  if systemctl is-active --quiet xcoef; then
    grn "✔ آپدیت انجام شد ($new). تنظیمات و داده‌ها حفظ شدند."
  else
    red "سرویس با نسخه جدید بالا نیامد؛ بازگشت به نسخه قبلی..."
    if [[ -d "$APP_DIR.prev" ]]; then rm -rf "$APP_DIR"; mv "$APP_DIR.prev" "$APP_DIR"; systemctl restart xcoef; fi
    journalctl -u xcoef -n 30 --no-pager; exit 1
  fi
}

do_uninstall(){
  need_root
  blu "════════ حذف XCoef ════════"
  ylw "توجه: حجمی که تاکنون با ضریب از کاربران کسر شده، در پنل باقی می‌ماند (حذف، مصرف‌ها را برنمی‌گرداند)."
  ylw "در صورت نیاز قبل از حذف برای کاربر دلخواه: xcoef refund <email>"
  confirm "ادامه می‌دهید؟" "$([[ $YES -eq 1 ]] && echo y || echo n)" || exit 0
  if [[ -f "$APP_DIR/xcoef.py" ]]; then "$BIN" backup >/dev/null 2>&1 && grn "✔ پشتیبان نهایی گرفته شد" || true; fi
  systemctl disable --now xcoef >/dev/null 2>&1 || true
  rm -f "$UNIT"; systemctl daemon-reload
  if confirm "جداول کمکی XCoef (xcoef_checkpoint/journal/meta) از دیتابیس پنل حذف شوند؟" y; then
    APP_DIR="$APP_DIR" python3 - <<'EOF' || ylw "حذف جداول ناموفق بود (می‌توانید دستی حذف کنید)"
import sys, os; sys.path.insert(0, os.environ["APP_DIR"]); import xcoef
cfg = xcoef.load_config(); p = xcoef.PanelDB(cfg); c = p.connect()
for t in ("xcoef_checkpoint", "xcoef_journal", "xcoef_meta"):
    p.execute(c, "DROP TABLE IF EXISTS %s" % t)
if p.kind != "sqlite": c.commit()
c.close(); print("  ✔ جداول کمکی حذف شدند")
EOF
  fi
  local keep=1
  confirm "داده‌ها، گزارش‌ها و نسخه‌های پشتیبان ($DATA_DIR) هم حذف شوند؟" n && keep=0
  rm -rf "$APP_DIR" "$APP_DIR.prev" "$BIN" "$LOG_DIR"
  if [[ $keep -eq 0 ]]; then rm -rf "$DATA_DIR" "$CONF_DIR"; else ylw "داده‌ها در $DATA_DIR و تنظیمات در $CONF_DIR حفظ شدند"; fi
  grn "✔ XCoef حذف شد. پنل 3X-UI دست‌نخورده باقی ماند."
}

case "$ACTION" in
  install) do_install;;
  update) do_update;;
  uninstall|remove) do_uninstall;;
  *) die "استفاده: install.sh [install|update|uninstall] [--yes --coef 1.5 --port 2097 --user admin --pass ... --version v1.0.0 --force]";;
esac
