<div dir="rtl">

# XCoef — سیستم ضریب مصرف حجم برای پنل ثنایی (3X-UI)

[![CI](https://github.com/Arshia988/Xcoef/actions/workflows/ci.yml/badge.svg)](https://github.com/Arshia988/Xcoef/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/Arshia988/Xcoef?sort=semver)](https://github.com/Arshia988/Xcoef/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-teal.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-3.8%2B-blue)

XCoef مصرف واقعی هر کاربر را از پنل 3X-UI می‌خواند، ضریب تعیین‌شده را روی آن اعمال می‌کند و حجم محاسبه‌شده را از سهمیه کاربر کسر می‌کند. این کار بدون تغییر دستی حجم‌ها و بدون دست‌کاری فایل‌های پنل انجام می‌شود و هیچ حجمی دوبار کسر نمی‌شود.

```bash
bash <(curl -Ls https://raw.githubusercontent.com/Arshia988/Xcoef/main/install.sh)
```

| ضریب | مصرف واقعی | کسر از سهمیه |
|---|---|---|
| 1 | 10 GB | 10 GB |
| 1.2 | 10 GB | 12 GB |
| 1.5 | 10 GB | 15 GB |
| 2 | 10 GB | 20 GB |
| 2.75 | 10 GB | 27.5 GB |
| 3 | 10 GB | 30 GB |

**امکانات:** ضریب عمومی و اختصاصی هر کاربر (با اولویت ضریب اختصاصی) · ضریب اعشاری · روشن و خاموش کردن سیستم · محاسبه دقیق بر اساس اختلاف مصرف، بدون کسر دوباره حتی پس از کرش یا ری‌استارت · گزارش روزانه و ماهانه (شمسی) · تاریخچه ضرایب · داشبورد وب تاریک و واکنش‌گرا · CLI کامل · پشتیبان‌گیری خودکار · نصب، آپدیت و حذف تک‌دستوری · پشتیبانی از SQLite و PostgreSQL.

</div>

<details>
<summary><b>English summary</b></summary>

**XCoef** is a traffic-coefficient add-on for the [3X-UI](https://github.com/MHSanaei/3x-ui) panel.
With a coefficient `k`, every 10 GB a user really consumes is charged as `10 × k` GB against their quota.

* Global and per-user coefficients (per-user wins), decimals like `1.2`, `1.5`, `2.75`, on/off switch.
* **Exactly-once accounting:** each cycle charges only the *delta* since the last checkpoint. The extra bytes XCoef adds are stored in the checkpoint within the **same database transaction** as the counter update, so they are never counted again, even after a crash or `kill -9` at any point (covered by a stress test).
* Handles traffic resets/auto-renewal, new/deleted/renamed clients, manual edits, disabled periods and DB restores safely.
* Separate state DB with daily/monthly reports, coefficient history, events; dark RTL web dashboard; CLI; automatic backups.
* One-line installer for Ubuntu/Debian with systemd, `xcoef update` (latest GitHub release, auto-rollback) and `xcoef uninstall`.
* Pure Python 3.8+ standard library (psycopg2 only for PostgreSQL panels).

```bash
bash <(curl -Ls https://raw.githubusercontent.com/Arshia988/Xcoef/main/install.sh)
```
</details>

<div dir="rtl">

---|---|---|
| 1 | 10 GB | 10 GB |
| 1.2 | 10 GB | 12 GB |
| 1.5 | 10 GB | 15 GB |
| 2 | 10 GB | 20 GB |
| 2.75 | 10 GB | 27.5 GB |
| 3 | 10 GB | 30 GB |

---

## ۱. بررسی پنل پیش از پیاده‌سازی (نسخه‌های جدید 3X-UI)

- مصرف هر کلاینت در جدول **`client_traffics`** ذخیره می‌شود (ستون‌های `id`، `email`، `up`، `down`، `total` و ...). سهمیه در `total` است و پنل وقتی `up + down >= total` شود، کاربر را خودش غیرفعال می‌کند.
- پنل ترافیک را به‌صورت **افزایشی و اتمیک** (`up = up + ?`) ثبت می‌کند، نه با بازنویسی کل مقدار. یعنی هر بایتی که XCoef اضافه کند، با نوشتن بعدی پنل از بین نمی‌رود.
- `email` در کل پنل یکتاست و یک کلاینت ممکن است به چند اینباند وصل باشد؛ ولی فقط **یک ردیف ترافیک مشترک** دارد. بنابراین چند اینباند به‌طور خودکار پشتیبانی می‌شود.
- دیتابیس پیش‌فرض SQLite در `/etc/x-ui/x-ui.db` است. اگر در `/etc/default/x-ui` مقدار `XUI_DB_TYPE=postgres` تنظیم شده باشد، پنل از PostgreSQL استفاده می‌کند. نصب‌کننده هر دو حالت را تشخیص می‌دهد.
- API پنل یک endpoint با نام `clients/updateTraffic` دارد، ولی این endpoint مقدار **مطلق** را جایگزین می‌کند. اگر بین خواندن و نوشتن، پنل ترافیک جدیدی ثبت کند، آن ترافیک گم می‌شود (race condition). به همین دلیل XCoef از آن استفاده نمی‌کند.
- روش «کم‌کردن از `total`» هم کنار گذاشته شد: با هر ریست یا تمدید خودکار، سهمیه کاربر برای همیشه کوچک‌تر می‌ماند.

**تصمیم نهایی:** حجم اضافه (`real × (k−1)`) با یک افزایش اتمیک به `up`/`down` همان کاربر اضافه می‌شود. پنل همان عدد «مصرف‌شده» را نمایش می‌دهد و بقیه کارها را خودش انجام می‌دهد: محدودیت حجم، غیرفعال‌سازی، ریست، ربات تلگرام و لینک سابسکریپشن.

---

## ۲. معماری

```
 Xray ──► 3X-UI (هر چند ثانیه:  up = up + real_delta)
                    │
                    ▼
        ┌──────── x-ui.db ───────────────────────────────┐
        │ client_traffics (up, down, total ...)  ◄── اصلی │
        │ xcoef_checkpoint / xcoef_journal / xcoef_meta   │ ◄── جداول کوچک کمکی
        └────────────────────────────────────────────────┘
                    ▲  یک تراکنش اتمیک در هر دوره
                    │
        XCoef service (systemd)  ──►  /var/lib/xcoef/state.db  (دیتابیس مجزا)
          ├─ موتور محاسبه                ضرایب، تاریخچه، گزارش ساعتی/روزانه/ماهانه،
          ├─ داشبورد وب (Dark/RTL)       رویدادها، لاگ دوره‌ها، فهرست پشتیبان‌ها
          └─ CLI: xcoef ...
```

### چرا سه جدول کوچک داخل دیتابیس پنل؟
طبق درخواست شما، همه داده‌ها (ضرایب، تاریخچه، گزارش‌ها) در **دیتابیس مجزا** (`state.db`) نگهداری می‌شوند. فقط «نقطه ثبت آخر» (Checkpoint) داخل دیتابیس پنل است و دلیل فنی آن این است:
افزایش مصرف کاربر و ثبت Checkpoint باید **در یک تراکنش** انجام شوند. اگر در دو دیتابیس جدا باشند و سرور دقیقاً بین دو commit خاموش شود، معلوم نیست حجم اضافه اعمال شده یا نه. نتیجه یا کسر دوباره است یا از دست رفتن محاسبه. با یک تراکنش، یا هر دو اعمال می‌شوند یا هیچ‌کدام. این جداول پیشوند `xcoef_` دارند، پنل آن‌ها را نادیده می‌گیرد و هنگام حذف XCoef پاک می‌شوند.

---

## ۳. روش محاسبه و جلوگیری از محاسبه دوباره (مهم‌ترین بخش)

برای هر کاربر در هر دوره (پیش‌فرض هر ۶۰ ثانیه):

```
BEGIN IMMEDIATE                         ← قفل نوشتن؛ پنل بین خواندن و نوشتن ما چیزی تغییر نمی‌دهد
  cur        = client_traffics.up            (و جداگانه برای down)
  real_delta = cur − checkpoint.last         ← فقط اختلاف، نه کل مصرف
  extra      = real_delta × (k − 1)          ← حساب صحیح با باقیمانده (carry)، بدون خطای گرد کردن
  client_traffics.up += extra                ← افزایش اتمیک
  checkpoint.last     = cur + extra          ← ★ حجم اضافه خودِ XCoef جزو نقطه ثبت می‌شود
  journal ← رکورد این دوره (برای گزارش)
COMMIT
```

**★ چرا حلقه و کسر چندباره ایجاد نمی‌شود:** چون `checkpoint.last` بعد از هر دوره شامل حجم اضافه خود XCoef است، در دوره بعد `cur − last` فقط ترافیکی را نشان می‌دهد که **پنل** از آن لحظه به بعد ثبت کرده. حجم اضافه هرگز دوباره «مصرف جدید» دیده نمی‌شود و دوباره در ضریب ضرب نمی‌شود. اجرای ۱۰۰ دوره پشت‌سرهم بدون ترافیک جدید، دقیقاً هیچ تغییری ایجاد نمی‌کند (تست شده).

**ری‌استارت و قطعی برق:** Checkpoint و افزایش مصرف در یک commit هستند:
- اگر سرور قبل از commit خاموش شود، هیچ‌چیز اعمال نشده و دوره بعد همان اختلاف را از نو حساب می‌کند.
- اگر بعد از commit خاموش شود، همه‌چیز ثبت شده و دوره بعد از همان نقطه ادامه می‌دهد.
- اگر بین commit و ثبت گزارش خاموش شود، رکورد journal در دیتابیس پنل باقی می‌ماند و در اجرای بعدی فقط یک بار (idempotent) وارد گزارش‌ها می‌شود.
- اگر سرویس ساعت‌ها خاموش باشد، پس از روشن شدن کل ترافیکِ این فاصله از آخرین Checkpoint یک‌بار و با ضریب محاسبه می‌شود.

| وضعیت | رفتار XCoef |
|---|---|
| اولین اجرا (نصب) | مصرف فعلی همه کاربران نقطه شروع (Baseline) می‌شود و مصرف قدیمی هرگز در ضریب ضرب نمی‌شود |
| ریست ترافیک / تمدید خودکار | کاهش شمارنده تشخیص داده می‌شود و Baseline دوباره تنظیم می‌شود؛ مقدار جدید هرگز دوباره کسر نمی‌شود |
| کاربر جدید | از اولین بایت با ضریب محاسبه می‌شود |
| حذف کاربر | Checkpoint او پاک می‌شود و آمار گذشته‌اش در گزارش‌ها می‌ماند |
| تغییر نام (ایمیل) کاربر | بر اساس `id` ردیف شناسایی می‌شود و ضریب اختصاصی خودکار به نام جدید منتقل می‌شود |
| تغییر ضریب | ابتدا مصرف معوق با **ضریب قبلی** تسویه می‌شود و سپس ضریب جدید اعمال می‌گردد (هیچ اثر برگشتی ندارد) |
| غیرفعال‌کردن سیستم | مصرف ۱:۱ حساب می‌شود ولی ردیابی ادامه دارد؛ پس از فعال‌سازی، مصرف دوره خاموشی دوباره ضرب نمی‌شود |
| افزایش دستی مصرف، ایمپورت کاربر با مصرف قبلی | محافظ «حداکثر سرعت ممکن» (پیش‌فرض 2000 Mbps برای هر کاربر) آن را ناهنجاری تشخیص می‌دهد، در ضریب ضرب نمی‌کند و هشدار ثبت می‌کند |
| ضریب کمتر از 1 (مثلاً 0.5) | پشتیبانی می‌شود (تخفیف)؛ مصرف هرگز کمتر از مقدار ثبت‌شده قبلی نمی‌شود |
| حذف جداول کمکی / مهاجرت به PostgreSQL | Baseline امن دوباره ساخته می‌شود (هیچ کسر تکراری رخ نمی‌دهد) و هشدار ثبت می‌شود |
| بازگردانی دیتابیس پنل از پشتیبان | Checkpoint همراه همان فایل برمی‌گردد و با داده‌های آن سازگار است |

**هماهنگی با نوشتن‌های پنل:** در SQLite، XCoef با `PRAGMA data_version` تغییرات دیتابیس را دنبال می‌کند و درست **بعد از** commit ترافیک پنل اجرا می‌شود. تراکنش آن هم بسیار کوتاه است (حدود ۵ میلی‌ثانیه برای ۱۰۰۰ کاربر و حدود ۹۰ میلی‌ثانیه برای ۲۰٬۰۰۰ کاربر). به این ترتیب قفل XCoef با نوشتن‌های پنل تداخل پیدا نمی‌کند.

---

## ۴. نصب (Ubuntu / Debian)

### نصب تک‌خطی (آخرین Release)
```bash
bash <(curl -Ls https://raw.githubusercontent.com/Arshia988/Xcoef/main/install.sh)
```

### نصب یک نسخه مشخص
```bash
XCOEF_VERSION=v1.0.0 bash <(curl -Ls https://raw.githubusercontent.com/Arshia988/Xcoef/main/install.sh)
```

### نصب از فایل فشرده (بدون دسترسی به GitHub روی سرور)
فایل `xcoef-<version>.tar.gz` را از صفحه [Releases](https://github.com/Arshia988/Xcoef/releases) دانلود کنید، روی سرور منتقل کنید و این دستور را بزنید:
```bash
tar -xzf xcoef-1.0.0.tar.gz && cd xcoef-1.0.0 && sudo bash install.sh
```

### آپدیت
```bash
xcoef update            # آخرین Release؛ تنظیمات و داده‌ها حفظ می‌شوند و در صورت خطا به نسخه قبل برمی‌گردد
xcoef update --force    # نصب مجدد همان نسخه
```

### نصب بدون پرسش
```bash
sudo bash install.sh install --yes --coef 1.5 --port 2097 --user admin --pass 'StrongPass123'
# Docker یا مسیر غیراستاندارد:  --db /path/to/x-ui.db      بدون داشبورد:  --no-web
```

**مراحل نصب‌کننده:** بررسی root و سیستم‌عامل ← شناسایی باینری، نسخه و نوع دیتابیس پنل (از `/etc/default/x-ui`) ← نصب پیش‌نیازها (python3، sqlite3 و در صورت نیاز psycopg2 و pg_dump) ← بررسی ساختار `client_traffics` ← کپی فایل‌ها ← ساخت تنظیمات، پورت تصادفی آزاد، مسیر مخفی و رمز داشبورد (اگر پنل گواهی SSL داشته باشد، داشبورد هم HTTPS می‌شود) ← **پشتیبان‌گیری از دیتابیس پنل** ← ثبت Baseline ← فعال‌سازی سرویس systemd ← باز کردن پورت در ufw (اختیاری).

> اگر از قابلیت Multi-Node پنل استفاده می‌کنید، XCoef را **فقط روی پنل Master** نصب کنید. نصب هم‌زمان روی Master و Node باعث اعمال دوباره ضریب می‌شود.

---

## ۵. استفاده

### داشبورد وب
آدرس با دستور `xcoef web-info` نمایش داده می‌شود. امکانات داشبورد:
- روشن و خاموش کردن سیستم
- مشاهده و تغییر ضریب عمومی
- مدیریت ضریب اختصاصی کاربران
- جدول کاربران: ضریب فعال و منبع آن، مصرف واقعی، مصرف با ضریب، حجم اضافه کسرشده، مصرف و سهمیه در پنل، باقی‌مانده، زمان آخرین محاسبه
- نمودار و گزارش روزانه و ماهانه (تقویم شمسی)
- تاریخچه تغییر ضرایب
- رویدادها و دوره‌های محاسبه
- وضعیت سرویس
- پشتیبان‌گیری
- برگشت حجم اضافه یک کاربر

امنیت داشبورد: رمز با PBKDF2 ذخیره می‌شود، کوکی HttpOnly و SameSite است، محافظت CSRF دارد، تلاش‌های ناموفق ورود محدود می‌شوند و آدرس داشبورد یک مسیر مخفی تصادفی است.

### خط فرمان
```bash
xcoef status                      # وضعیت سرویس، ضریب عمومی، آخرین محاسبه، مصرف امروز/ماه
xcoef global                      # نمایش ضریب عمومی
xcoef global 1.5                  # تغییر ضریب عمومی
xcoef set user@mail 2.75 --note vip   # ضریب اختصاصی (بر ضریب عمومی اولویت دارد)
xcoef unset user@mail             # حذف ضریب اختصاصی
xcoef enable | xcoef disable      # فعال/غیرفعال کردن کل سیستم
xcoef list [--search ali]         # مصرف واقعی / با ضریب / اضافه / سهمیه
xcoef report daily|monthly [--email user@mail]
xcoef history                     # تاریخچه تغییر ضرایب
xcoef events                      # رویدادها (ریست، ناهنجاری، خطا، ...)
xcoef backup                      # پشتیبان فوری از دیتابیس پنل
xcoef refund user@mail            # برگشت حجم اضافه‌ای که از آخرین ریست کسر شده
xcoef run-once | doctor | logs | restart | passwd | web-info
xcoef update | xcoef uninstall
```

---

## ۶. فایل‌ها و مسیرها

| مسیر | محتوا |
|---|---|
| `/opt/xcoef/` | برنامه (`xcoef.py`، `ui.html`، `install.sh`) |
| `/etc/xcoef/config.json` | تنظیمات (دسترسی 600) |
| `/var/lib/xcoef/state.db` | دیتابیس مجزا: ضرایب، تاریخچه، گزارش‌ها، رویدادها |
| `/var/lib/xcoef/backups/` | پشتیبان‌های فشرده دیتابیس پنل (پیش‌فرض ۱۰ نسخه آخر نگهداری می‌شود) |
| `/var/log/xcoef/xcoef.log` | لاگ چرخشی (به‌علاوه `journalctl -u xcoef`) |
| `/etc/systemd/system/xcoef.service` | سرویس |

تنظیمات مهم `config.json`:
- `interval`: فاصله دوره‌ها بر حسب ثانیه
- `max_user_rate_mbps`: محافظ ناهنجاری؛ مقدار 0 یعنی خاموش
- `backup_interval_hours` و `backup_keep`
- `calendar`: `jalali` یا `gregorian`
- `log_level`: برای عیب‌یابی دقیق مقدار `DEBUG` بگذارید تا جزئیات هر کاربر در هر دوره ثبت شود

بعد از تغییر تنظیمات: `systemctl restart xcoef`.

### بازگردانی پشتیبان (SQLite)
```bash
systemctl stop xcoef x-ui
cp /etc/x-ui/x-ui.db /root/x-ui.db.before-restore
gunzip -c /var/lib/xcoef/backups/x-ui-YYYYMMDD-HHMMSS-xxxx.db.gz > /etc/x-ui/x-ui.db
systemctl start x-ui xcoef
```

---

## ۷. نکات و محدودیت‌ها

- پنل 3X-UI عدد **مصرف با ضریب** را نمایش می‌دهد (مثل حالتی که کاربر واقعاً همان مقدار مصرف کرده باشد). این عدد در ربات تلگرام و سابسکریپشن هم دیده می‌شود. مصرف واقعی در داشبورد XCoef نمایش داده می‌شود.
- آمار کلی اینباندها (`inbounds.up/down`) دست نمی‌خورد و همچنان مصرف واقعی سرور را نشان می‌دهد.
- بعد از ریست ترافیک، ترافیکِ بین لحظه ریست و دوره بعدی (حداکثر یک دوره، پیش‌فرض ۶۰ ثانیه) بدون ضریب حساب می‌شود. این انتخاب عمدی است تا ریست یا کاهش دستی مصرف هرگز باعث کسر اضافه نشود.
- حذف XCoef مصرف‌های کسرشده را برنمی‌گرداند. در صورت نیاز، پیش از حذف از `xcoef refund` استفاده کنید.
- پشتیبانی از PostgreSQL پیاده‌سازی شده (قفل `SELECT ... FOR UPDATE`، psycopg2 و pg_dump)، اما در محیط توسعه فقط روی SQLite تست شده است. قبل از استفاده روی PostgreSQL، ابتدا روی یک سرور آزمایشی امتحان کنید.

## ۸. ساختار پروژه

```
xcoef/
├── app/
│   ├── xcoef.py          # موتور محاسبه، دیتابیس‌ها، وب‌سرور، CLI (فقط کتابخانه استاندارد Python)
│   └── ui.html           # داشبورد وب (تاریک، RTL، واکنش‌گرا)
├── tests/test_engine.py  # تست سناریوها + تست استرس کرش و هم‌زمانی
├── install.sh            # نصب / آپدیت / حذف
├── scripts/
│   ├── set-repo.sh       # تنظیم آدرس ریپو در همه فایل‌ها
│   └── build-release.sh  # ساخت بسته Release
├── .github/              # CI، Release خودکار، قالب Issue و PR
├── CHANGELOG.md  CONTRIBUTING.md  SECURITY.md  LICENSE
```

انتشار نسخه جدید: مقدار `VERSION` را در `app/xcoef.py` تغییر دهید، `CHANGELOG.md` را به‌روز کنید، سپس `git tag vX.Y.Z && git push --follow-tags` را اجرا کنید. ورک‌فلوی Release تست‌ها را اجرا می‌کند، بسته را می‌سازد و Release را منتشر می‌کند (جزئیات در [CONTRIBUTING.md](CONTRIBUTING.md)).

## ۹. تست‌ها
```bash
python3 tests/test_engine.py
```
تست‌ها ۵۵ مورد را بررسی می‌کنند: همه سناریوهای جدول بالا، ضرایب 1 / 1.2 / 1.5 / 2 / 2.75 / 3 / 0.5، دقت محاسبه اعشاری، refund، و **تست استرس**. در تست استرس یک «پنل شبیه‌سازی‌شده» مداوم ترافیک می‌نویسد و XCoef ده‌ها بار در حساس‌ترین لحظه‌ها (قبل از commit، بعد از commit و بعد از ثبت گزارش) با `kill -9` متوقف می‌شود. این تست روی هر دو حالت journal در SQLite (DELETE و WAL) اجرا شد و نتیجه در همه موارد برای همه کاربران دقیقاً `مصرف واقعی × ضریب` بود؛ بدون حتی یک بایت کسر تکراری یا گم‌شده.

## مجوز
[MIT](LICENSE) — این پروژه وابستگی رسمی به پروژه 3X-UI ندارد.

</div>
