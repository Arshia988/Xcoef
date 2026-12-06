# Security Policy

## Supported versions
Only the latest release receives security fixes.

## Reporting a vulnerability
Please **do not** open a public issue for security problems.
Use GitHub's private reporting instead: *Security → Report a vulnerability* on this repository.
Include the XCoef version (`xcoef version`), 3X-UI version and steps to reproduce.

## Hardening recommendations
- Keep the dashboard on a random port and secret path (installer default) and use a strong password (`xcoef passwd`).
- Prefer HTTPS: if the panel has a certificate, the installer reuses it automatically.
- Alternatively bind the dashboard to `127.0.0.1` (`web.host` in `/etc/xcoef/config.json`) and use an SSH tunnel.
