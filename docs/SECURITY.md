# Security

## Automated checks

Run the security check from the repository root:

```powershell
# install the optional scanners once
uv pip install --python .venv\Scripts\python.exe -r requirements-dev.txt

# full check: Django deploy check, dependency audit, bandit, secret scan
.venv\Scripts\python.exe scripts\security_check.py

# faster partial runs
.venv\Scripts\python.exe scripts\security_check.py --skip-audit --skip-bandit
.venv\Scripts\python.exe scripts\security_check.py --json
```

| Step | Tool | What it verifies |
| --- | --- | --- |
| Deploy check | `manage.py check --deploy` | Django's production warnings (HSTS, HTTPS redirect, cookies, secret key, ...) |
| Dependency audit | `pip-audit` | Known CVEs in installed packages |
| SAST | `bandit` | Dangerous Python patterns (shell injection, weak crypto, ...) |
| Secret scan | built-in regexes over `git ls-files` | Private keys, cloud tokens, hardcoded credentials |

Exit code is `1` when any HIGH/CRITICAL finding exists. `pip-audit`/`bandit`
are skipped with a hint when not installed. Matched secrets are always masked
in the output - never paste unmasked values into tickets.

### Known baseline

- Deploy warnings `security.W004` (HSTS) and `security.W008` (HTTPS redirect)
  disappear once `DJANGO_HSTS_SECONDS` / `DJANGO_SSL_REDIRECT` are set for a
  TLS deployment. `security.W019` is expected: `X_FRAME_OPTIONS` stays
  `SAMEORIGIN` because the app renders same-origin iframes (auth overlays).
- The secret scan flags a handful of test-fixture credential variables in
  `tests*.py` and `create-replicator.sh`. Diff against that baseline; any *new*
  hit must be investigated. Never commit real credentials.

## Current posture

- **Authentication**: custom `UserManagement` user, Django password
  validators, database-backed sessions (`HttpOnly`, `SameSite=Lax`, idle
  timeout `USER_IDLE_TIMEOUT_SECONDS`, default 1800 s, browser-close expiry),
  one active device per user (`SingleDeviceSessionMiddleware` +
  `UserDeviceSession`).
- **Authorization**: role hierarchy `Executor < Night-SPOC < Validator <
  Admin` in `dashboard/access.py`; page views use `module_access` (403 page)
  and module data APIs `module_access_json` (403 JSON). Unknown roles fail
  closed to Executor; `staff_only` entries require `is_staff` (superuser does
  not bypass the hierarchy).
- **Request safety**: CSRF middleware (cookie stays readable by JS for AJAX -
  do not set `CSRF_COOKIE_HTTPONLY`), template autoescaping, `X_FRAME_OPTIONS`
  `SAMEORIGIN`, Content-Security-Policy (Django 6 CSP middleware,
  `DJANGO_ENABLE_CSP`), Referrer-Policy `same-origin`, `nosniff`.
- **Uploads**: size/count caps, magic-byte image validation (PNG/JPEG/GIF/WebP
  only), inline images served with a sandboxing CSP.
- **Outlook helper**: binds to loopback `127.0.0.1:8765` only, with an
  optional CORS origin allowlist - never expose that port externally.
- **Task state**: per-user/per-session ownership checks and path-traversal
  guards for downloads; error responses do not leak tracebacks.

## Production hardening

Set these in `cr_process_automation/dashboard/.env` or the process
environment:

| Variable | Recommended |
| --- | --- |
| `DJANGO_DEBUG` | `False` |
| `DJANGO_SECRET_KEY` | long random value (`python -c "import secrets; print(secrets.token_urlsafe(50))"`) |
| `DJANGO_ALLOWED_HOSTS` | your real host names |
| `DJANGO_CSRF_TRUSTED_ORIGINS` | `https://<your-host>` |
| `DJANGO_BEHIND_PROXY` | `True` behind nginx/TLS |
| `DJANGO_SECURE_COOKIES` | `True` on HTTPS |
| `DJANGO_HSTS_SECONDS` | `31536000` once HTTPS is permanent |
| `DJANGO_SSL_REDIRECT` | `True` on HTTPS |
| `DJANGO_ENABLE_CSP` | `True` (default) |

## Reporting a vulnerability

Report privately to the PS-CORE automation team (repository maintainers) -
never in a public issue with a proof of concept or credentials. Include the
affected page/endpoint, reproduction steps, impact and version/commit. If a
secret may be exposed, rotate it immediately and say so in the report.

Dependencies must be re-audited after any upgrade: re-run
`security_check.py` (or at least `pip-audit`) whenever `requirements.txt` or
`uv.lock` changes.
