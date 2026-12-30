# CR Process Automation Django

This is a Django-based web application for automating Change Request (CR) processes.

The app runs as a standard **WSGI** application on Windows and Linux (including a
Linux VM or WSL2 guest running inside a Windows host). A single launcher
(`wsgi_app.py`) picks the right server for the host platform:

| Platform | WSGI server | Notes |
| --- | --- | --- |
| Linux / macOS (incl. Linux VM, WSL2) | **Gunicorn** (`gthread`) | falls back to Waitress if Gunicorn is absent |
| Windows | **Waitress** (threaded) | pure-Python, no build tools needed |

Static files are served by **WhiteNoise** from Django itself, so the app is
self-contained and an external reverse proxy (nginx) is optional — though it is
recommended in production for TLS and caching.

```mermaid
flowchart LR
    User["Browser dashboard"] --> Django["Django app<br/>WSGI: Waitress / Gunicorn"]
    Django --> Registry["RUN_REGISTRY<br/>per-user runtimes"]
    Registry --> Tasks["Task modules<br/>isolated background threads"]
    Tasks --> Portals["ITSM / NIAM portals<br/>via Playwright"]
    Tasks --> Artifacts["Per-region Excel / zip artefacts"]
    Artifacts --> Downloads["Consolidated downloads"]
    Django --> DB[("SQLite / PostgreSQL<br/>master + replica")]
    Browser2["Browser page"] --> Helper["Outlook helper :8765"]
    Helper --> Outlook["Desktop Outlook"]
```

## Documentation

| Document | Use it for |
| --- | --- |
| [`docs/ARCHITECTURE_DESIGN.md`](docs/ARCHITECTURE_DESIGN.md) | System design: features, architecture, high-level design (HLD), and low-level design (LLD) of every subsystem. |
| [`docs/PROJECT_DOCUMENTATION.md`](docs/PROJECT_DOCUMENTATION.md) | Consolidated project guide: modules/files, features, tabs, exceptions, runtime flow, and operations. |
| [`docs/TEAM_HANDOVER.md`](docs/TEAM_HANDOVER.md) | Day-to-day operations, task workflows, region locks, NIAM MFA, and troubleshooting. |
| [`docs/TECHNICAL_BACKEND.md`](docs/TECHNICAL_BACKEND.md) | Backend internals: endpoints, runtime isolation, models, routing, and concurrency. |
| [`docs/FRONTEND_UI.md`](docs/FRONTEND_UI.md) | Frontend reference: theme tokens, dark mode, favicon, motion, and static-asset behaviour. |
| [`docs/ROLE_ACCESS.md`](docs/ROLE_ACCESS.md) | Role hierarchy, the `NAV_SECTIONS` access registry, navigation, and page/API gating. |
| [`docs/TEAM_AVAILABILITY.md`](docs/TEAM_AVAILABILITY.md) | Team availability entry/analysis pages, APIs, and realtime WebSocket updates. |
| [`docs/MAIL_SERVICE.md`](docs/MAIL_SERVICE.md) | Outlook mail queue, `outlook_bridge` architecture, Mail ID Database, and security controls. |

## Screenshots

| Home hub | CR Planning |
| --- | --- |
| ![Home hub](docs/images/home.png) | ![CR Planning](docs/images/cr-planning.png) |

| Team Availability | Team Availability Analysis |
| --- | --- |
| ![Team Availability](docs/images/team-availability.png) | ![Team Availability Analysis](docs/images/team-availability-analysis.png) |

More page captures live in [`docs/images/`](docs/images) (login, dashboard, Night-SPOC, Night Execution, Region CRs, CR History, CR-Wise Status, Mail ID Database, NIAM Template DB, NIAM Credentials, Contact Us).

## Quick start

```bash
# 1. Create an environment and install dependencies
python -m venv .venv
. .venv/bin/activate                 # Windows: .venv\Scripts\activate
pip install -r requirements.txt

# 2. Download the Playwright browser used by the automation tasks
python setup_browsers.py

# 3. Configure the environment (see below), then start the server
./start.sh                           # Linux / macOS / Linux VM
start.bat                            # Windows
```

`start.sh` / `start.bat` run migrations + `collectstatic` and then bind
`0.0.0.0:9000` by default. Open `http://<server-ip>:9000/` from a client; the
launcher prints the reachable URL(s) on startup. Pass `--port 8000` explicitly
if you are using the sample nginx configuration.

Staff accounts also get the operations dashboard at `/admin/` (task health,
region locks, recent runs, and per-user logs). Django's model CRUD admin is
mounted separately at `/admin/models/`.

> **Headless Linux:** the automation launches a *non-headless* Chromium, so a
> virtual display is required when there is no desktop session. `start.sh`
> automatically wraps the server in `xvfb-run` when `DISPLAY` is unset. Install
> it with `sudo apt-get install xvfb` (disable the wrapper with `NO_XVFB=1`).

## Configuration

Environment variables are read from `cr_process_automation/dashboard/.env` or
the process environment. Common variables:

| Variable | Default | Purpose |
| --- | --- | --- |
| `DJANGO_SECRET_KEY` | insecure dev key | set a unique value in production |
| `DJANGO_DEBUG` | `True` | set `False` for production |
| `DJANGO_ALLOWED_HOSTS` | `*` | comma/space separated hosts; restrict in production |
| `DJANGO_CSRF_TRUSTED_ORIGINS` | *(empty)* | e.g. `https://cr-app.internal` when behind TLS |
| `DJANGO_BEHIND_PROXY` | `False` | trust `X-Forwarded-Proto`/`X-Forwarded-Host` from nginx |
| `DJANGO_SECURE_COOKIES` | `False` | mark session/CSRF cookies `Secure` (HTTPS only) |
| `DJANGO_HSTS_SECONDS` | `0` | HSTS max-age; set e.g. `31536000` behind real TLS |
| `DJANGO_SSL_REDIRECT` | `False` | redirect all requests to HTTPS |
| `DJANGO_ENABLE_CSP` | `True` | Content-Security-Policy middleware (Django 6+) |
| `DJANGO_MAX_UPLOAD_BYTES` | `54525952` (52 MB) | request body cap for multipart uploads |
| `DJANGO_MAX_UPLOAD_FILES` | `40` | max files per multipart request |
| `ERICSSON_HOLIDAY_URL` | *(empty)* | ERIlink URL of the Ericsson holiday calendar (used by `sync_holidays`) |
| `ERLINK_COOKIE` | *(empty)* | Cookie header from a logged-in ERIlink session for the download |
| `USER_IDLE_TIMEOUT_SECONDS` | `1800` (30 min) | logout after this period of real inactivity; polling does not extend it |
| `DJANGO_DOWNLOAD_DIR` | `~/Automation/PS_Core_Automation/Task_Wise_Automation` | root folder for generated task output files |
| `DB_*` / master-replica settings | local docker | PostgreSQL connection settings |

WSGI launcher options (also settable via `WSGI_*` env vars):

```bash
python wsgi_app.py --help
python wsgi_app.py --migrate --collectstatic --host 0.0.0.0 --port 8000
python wsgi_app.py --host 127.0.0.1 --port 9000 --threads 8   # behind nginx
python wsgi_app.py --server waitress                           # force a server
```

ASGI launcher (HTTP + WebSockets via Channels) - `asgi_app.py`, options via
`ASGI_*` env vars (Daphne by default, Uvicorn as fallback):

```bash
python asgi_app.py --help
python asgi_app.py --migrate --collectstatic --host 0.0.0.0 --port 9001
python asgi_app.py --server daphne                             # force a server
```

Use `wsgi_app.py` for plain HTTP deployments and `asgi_app.py` when live
updates (team availability, mail queue) must work over WebSockets; without an
ASGI server those pages fall back to polling.

> **Keep a single worker.** The dashboard keeps per-user task state in memory
> and runs automation in background threads, so run **one process with many
> threads** (`WSGI_WORKERS=1`, the default). Multiple worker *processes* would
> split that state and break status polling.

### WebSockets (Channels)

HTTP is still served by the WSGI launcher above. Realtime features (team
availability, mail queue status) additionally speak **WebSockets** through
Channels/Daphne (`cr_process_automation/asgi.py`):

```bash
python -m daphne -b 0.0.0.0 -p 9000 cr_process_automation.asgi:application
```

Without an ASGI server the pages keep working — the frontend falls back to
polling. The channel layer is `InMemoryChannelLayer` by default; set
`CHANNEL_REDIS_URL` to use `channels_redis` for multi-process deployments. The
single-worker constraint above still applies.

### Database

Database selection is automatic by default: when the Docker Engine is reachable,
the app uses the bundled PostgreSQL master/replica stack; otherwise it falls back
to local SQLite (`db.master.sqlite3`). Override with `DB_BACKEND=sqlite`,
`DB_BACKEND=postgresql`, or `DB_BACKEND=auto`. Set `DB_BACKEND=postgresql`
explicitly on hosts that must never fall back to SQLite.

```bash
cd cr_process_automation
python db_start.py              # auto: Docker up -> PostgreSQL, Docker down -> SQLite
python db_start.py --db sqlite  # force local SQLite; Docker is never contacted
python manage.py migrate
python manage.py loaddata cr_process_automation/sync_data.json
```

In SQLite mode, both `default` and `replica` point at the same migrated file;
streaming replication is not applicable. `db_stop.py` follows the same backend
selection and never runs Compose commands in SQLite mode. For an external
PostgreSQL instance, set `DB_BACKEND=postgresql` and point the `DB_*` settings at
it, then run the two `manage.py` commands above.

## Login sessions and result isolation

Sessions are stored in the database and expire after `USER_IDLE_TIMEOUT_SECONDS`
of real inactivity. Browser polling endpoints do not reset the idle clock, so an
open tab cannot keep a session alive forever. Log out (or idle expiry) clears
the user's in-memory run state immediately.

Every task start creates a `TaskRun` owned by `request.user` and the current
`session_key`. Logs are written as `TaskLog` rows against that run; every line
carries `[username]` and a timestamp, the UI only reads logs through that
owner/session filter, and the same lines are mirrored to
`logs/user_logs/<username>.log`. Private/legacy
`MEDIA_ROOT/task_runs/<run_key>/` downloads require that ownership, while shared
region artefacts may be downloaded by any logged-in user once they exist for
every selected region. Path traversal outside the allowed roots is rejected.

Generated task files are region-based:

```
settings.HOST_DOWNLOAD_FOLDER/{date}/CR_Hygiene_Checks/{region}/       task 2
settings.HOST_DOWNLOAD_FOLDER/{date}/BPMS_CR_Hygiene_Checks/{region}/   task 4
settings.HOST_DOWNLOAD_FOLDER/{date}/MOP_Attachment_Approvals/{region}/ tasks 5
settings.HOST_DOWNLOAD_FOLDER/{date}/Plan_Files_Download/{region}/{CR}_{Circle}/  task 3 plan files
settings.HOST_DOWNLOAD_FOLDER/Users/<username>/{date}/<Task-Name>/      consolidated downloads
```

Every task owns a folder and each selected region gets a subfolder inside it,
so no region folders are created at the date root. Tasks 2–5 use the
`%d-%b-%y` date label and write **one file per selected region** —
`CR_Hygiene_Checks_{region}.xlsx`, `BPMS_CR_Hygiene_Checks_{region}.xlsx`, and
`MOP_Attachment_Approval_status_{region}.xlsx`, each containing only that
region's CRs; task 3 downloads each CR's plans only under the CR's own region
folder. Tasks 1 and 9 write a single artefact that is copied into every
selected region folder. The CR Planning download button is shown only when the
artefact exists for **all** selected regions, independent of the task status
badge; clicking it builds the per-user consolidated file/zip named with the
selected regions joined by `and` (e.g. `CR_Hygiene_Checks_north_and_west.xlsx`).
Consolidated status workbooks keep the header styling and per-cell formatting
of the per-region files.
Older runs' private `MEDIA_ROOT/task_runs/<run_key>/` copies remain
downloadable.

Status badges are shared too. Each run writes a marker per selected region at
`settings.HOST_DOWNLOAD_FOLDER/.task_status/<task>/<date>/<region>.json`, and the
CR Planning badge reduces them with boolean AND: `Completed` only when every
selected region is Completed, `Failed` when any region is Failed, and `Pending`
otherwise. Artefacts from older runs that predate markers still count as
`Completed` when present for all selected regions. This needs no schema change.

`raw_report_file` and `planning_sheet` are shared per night/region and remain
guarded by the task modules' file locks. The `region` column already present on
`MasterCRDatabase` and `SelectedDateTable` is reused for the backend CR filter;
no new schema is required. Selecting a date and regions on CR Planning refreshes
the per-region CR counts in the task table from `MasterCRDatabase` via
`/filter-region-crs/`.

NIAM workbooks follow the same hierarchy:

```
settings.HOST_DOWNLOAD_FOLDER/<night>/NIAM_Excel_files/<region>/RITM Input_PS_Core_<night>.xlsx
settings.HOST_DOWNLOAD_FOLDER/<night>/NIAM_Excel_files/<region>/RITM Output_PS_Core_<night>.xlsx
```

"Save Changes" writes back to the region workbook(s) matching the saved rows.
Per-user isolation is retained for browser sessions and logs, not for the shared
region artefacts.

No schema change is required: region handling reuses the existing `region`
columns on `MasterCRDatabase` and `SelectedDateTable`. Restart the WSGI server
after deploying — Waitress/Gunicorn do not auto-reload code.

## Production behind nginx

Run the WSGI server on loopback and let nginx terminate TLS and serve static
files:

```bash
./start.sh --host 127.0.0.1 --port 8000      # Linux
start.bat  --host 127.0.0.1 --port 8000      # Windows
```

Use `deploy/nginx.conf` as a starting point and set on the app side:

```env
DJANGO_DEBUG=False
DJANGO_ALLOWED_HOSTS=cr-app.internal
DJANGO_CSRF_TRUSTED_ORIGINS=https://cr-app.internal
DJANGO_BEHIND_PROXY=True
DJANGO_SECURE_COOKIES=True
```

### Running inside a Linux VM on a Windows host

The guest reports Linux, so the launcher selects Gunicorn automatically. Make
sure the guest is reachable from the client / Windows host:

- Bind to `0.0.0.0` (default) or the VM's bridged IP, not just `127.0.0.1`.
- For NAT networking, forward a host port to the guest (e.g. VirtualBox
  "Port Forwarding": host `8080` → guest `8000`), or run nginx on the Windows
  host with `upstream cr_app { server <guest-ip>:8000; }`.
- Allow the port through the guest and host firewalls.

## Cross-platform notes

- The app is WSGI-compatible and works on both Windows and Linux.
- Use Gunicorn on Linux / Waitress on Windows — `wsgi_app.py` does this for you.
- File paths use `pathlib.Path`; cross-process file locking uses `fcntl` on
  Linux and `msvcrt` on Windows.
- All deployment-specific settings are environment variables.
