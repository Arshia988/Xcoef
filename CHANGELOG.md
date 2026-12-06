# Changelog

All notable changes to this project are documented here.
Format: [Keep a Changelog](https://keepachangelog.com/) · Versioning: [SemVer](https://semver.org/)

## [1.0.0] - 2026-12-06

### Added
- Exactly-once traffic coefficient engine for 3X-UI (`client_traffics`), delta-based with an atomic checkpoint stored in the same transaction as the counter update.
- Global coefficient, per-user coefficients (priority over global), decimal coefficients (up to 4 digits), enable/disable switch.
- Settle-before-change: pending traffic is charged with the old coefficient before a new one takes effect.
- Safe handling of first install (baseline), traffic reset/renewal, new/deleted/renamed clients, manual edits (plausibility guard), lost checkpoint tables and DB restores.
- Separate state database with hourly/daily/monthly reports (Jalali calendar), coefficient history, events and cycle log.
- Dark, RTL, responsive web dashboard with login, CSRF protection and optional TLS (reuses panel certificate).
- CLI: `status`, `global`, `set`, `unset`, `enable`, `disable`, `list`, `report`, `history`, `events`, `backup`, `refund`, `doctor`, `update`, `uninstall`.
- Online backups of the panel database (automatic + manual) with retention.
- One-line installer with panel/DB detection (SQLite, PostgreSQL), systemd service, update with automatic rollback, full uninstall.
- Test-suite incl. crash/concurrency stress test (kill -9 at critical points).

[1.0.0]: https://github.com/Arshia988/Xcoef/releases/tag/v1.0.0
