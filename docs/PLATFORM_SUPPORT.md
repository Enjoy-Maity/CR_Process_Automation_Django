# Platform Support & Deployment Guide

Scope: supported operating systems, minimum runtime/database versions, per-OS
installation notes, service deployment examples, and how to run the host
readiness checker (`scripts/platform_check.py`).

## 1. Support matrix

| Operating system | Supported versions / builds | Architecture | Support tier | Notes |
| --- | --- | --- | --- | --- |
| Windows 10 | **1809 (build 17763)** and newer (22H2 = build 19045 recommended) | 64-bit (x64) | **Supported** | Older Windows 10 builds (< 17763) are rejected. |
| Windows 11 | All releases (build 22000+) | 64-bit (x64) | **Supported** | Primary Windows desktop target. |
| Windows Server | **Server 2019 (1809, build 17763)**, Server 2022 (build 20348), Server 2025 (build 26100) or newer | 64-bit (x64) | **Supported** | Use the **python.org** installer, not Microsoft Store; install VC++ redistributable; enable long paths. |
| Linux (LTS) | **Ubuntu 20.04, 22.04, 24.04**; **RHEL / Rocky Linux 8, 9** | 64-bit (x86_64) | **Supported** | Kernel/glibc versions are informational (never hard-failed). Headed Chromium needs `DISPLAY` or **Xvfb**. |
| macOS | **macOS 11 (Big Sur) or newer** | 64-bit (Apple Silicon arm64 or Intel x86_64) | **Best effort** (`SUPPORTED-WITH-NOTES`) | Web dashboard works; Windows-oriented browser path and Outlook/NIAM desktop integrations are not native macOS targets. See [Known limitations](#7-known-limitations). |
| Older / 32-bit systems | Windows 7 / 8 / 8.1, Windows Server 2016 or older, Windows 10 < 1809; any 32-bit OS/Python; Python < 3.13 | 32-bit or 64-bit | **Unsupported** | `platform_check.py` reports `UNSUPPORTED` and exits `1`. |

## 2. Minimum versions

| Component | Minimum / target | Where enforced / configured |
| --- | --- | --- |
| OS build (Windows) | Build **17763** (Windows 10 1809 / Windows Server 2019), `major >= 10` | `platform_check.parse_windows_version()` / `is_supported_platform()` |
| Architecture | **64-bit** Python and OS (`struct.calcsize("P") * 8 == 64`) | `platform_check.py` hard check |
| Python | **3.13+** (`pyproject.toml` `requires-python = ">=3.13"`; Django `>=6.0.7` also requires 3.12+) | `pyproject.toml`, `platform_check.py` hard check |
| SQLite | Python stdlib `sqlite3` (SQLite 3.x with WAL support) | Default database (`DB_BACKEND=sqlite`), no external server |
| PostgreSQL | **PostgreSQL 16** in the bundled Docker stack (`postgres:16`); external **PostgreSQL 14–16+** recommended | `DB_BACKEND=postgresql`, Python driver `psycopg2-binary` (`import psycopg2`) |
| Playwright | `playwright>=1.61.0` + Chromium in `cr_process_automation/pw-browsers/chromium-*` | Installed by `python setup_browsers.py` |
| WSGI server | Waitress (`waitress>=3.0.2`, Windows/fallback) or Gunicorn (`gunicorn>=23`, Linux/macOS `gthread`) | Auto-selected by `wsgi_app.py` |
| ASGI server | Daphne (`daphne>=4.1`, default) or Uvicorn (fallback) | Auto-selected by `asgi_app.py` |

## 3. Running `platform_check.py`

The checker uses **only the Python standard library**, so it runs before any
project dependencies are installed.

```powershell
# Windows PowerShell (from the repository root)
python scripts\platform_check.py
# Using a project virtual environment explicitly:
& ".venv\Scripts\python.exe" scripts\platform_check.py
```

```bash
# Linux / macOS (from the repository root)
python3 scripts/platform_check.py
# Using a project virtual environment explicitly:
./.venv/bin/python scripts/platform_check.py
```

### Verdicts and exit codes

| Verdict | Exit code | Meaning |
| --- | --- | --- |
| `SUPPORTED` | `0` | Meets all hard requirements (64-bit, Python >= 3.13, supported Windows build / Linux LTS) with no host caveats. |
| `SUPPORTED-WITH-NOTES` | `0` | Meets hard requirements, but has non-blocking notes/hints (macOS best effort, `DISPLAY` unset on Linux, non-LTS distro, etc.). |
| `UNSUPPORTED` | `1` | Fails a hard requirement (32-bit, Python < 3.13, Windows build < 17763 or major < 10, unrecognized OS). |

### What it prints

- OS name, OS version, kernel/build number, architecture and 32/64-bit mode, Python version and executable path.
- Hard rule results (64-bit, Python >= 3.13, Windows build >= 17763 / major >= 10).
- Informational checks:
  - `psycopg2` importable (PostgreSQL driver available).
  - `sqlite3` stdlib importable (and its SQLite library version).
  - `playwright` package importable.
  - `cr_process_automation/pw-browsers/chromium-*` folder present (required by `dashboard/__init__.py` at import time).
  - On Linux: `DISPLAY` environment variable and kernel/glibc versions (informational; headed Chromium needs Xvfb when `DISPLAY` is unset).

### Unit-testable pure functions

`scripts/platform_check.py` keeps parsing and rules separate from I/O:

- `parse_windows_version(major, minor, build) -> dict` — returns `label`, `name`, `major`, `minor`, `build`, `supported`.
- `is_supported_platform(os_name, version_info, build, python_version, is_64bit) -> bool` — `True` when hard rules pass (Linux kernel/glibc and macOS version notes never hard-fail).
- `parse_os_release(text) -> dict` — parses `/etc/os-release` `KEY=VALUE` text (quotes, comments and `export ` prefixes handled) into a lowercase-keyed dict.

## 4. Install notes per OS

### 4.1 Windows 10 / 11 and Windows Server 2019+

1. **Install Python from python.org — NOT the Microsoft Store.**
   - Download the **64-bit Windows installer** for Python 3.13+ from <https://www.python.org/downloads/windows/>.
   - During setup tick **Add python.exe to PATH** and keep the **py launcher** option enabled.
   - Why not Microsoft Store: the Store's *App execution aliases* put stub `python.exe` / `python3.exe` launchers in `%LOCALAPPDATA%\Microsoft\WindowsApps`. They can re-open the Store, resolve to per-user sandboxed paths, and fail under Task Scheduler / NSSM service accounts ("Run whether user is logged on or not").
   - If Python was previously installed from the Store, disable the stubs under **Settings > Apps > Advanced app settings > App execution aliases** (turn off `python.exe` and `python3.exe` App Installer aliases), then verify:
     ```powershell
     python -c "import sys, struct; print(sys.executable, sys.version, struct.calcsize('P')*8)"
     ```
2. **Install the Visual C++ Redistributable (2015–2022, x64).**
   - Playwright's bundled Chromium and native Python wheels require the Microsoft Visual C++ runtime, which minimal / Server Core / fresh Windows Server images may lack.
   - Download and run `vc_redist.x64.exe` (`https://aka.ms/vs/17/release/vc_redist.x64.exe`), then reboot if prompted.
3. **Enable Win32 long paths.**
   - Automation outputs deep date/task/region folder trees (`HOST_DOWNLOAD_DIR\{date}\{task}\{region}\...`), which easily exceed 260 characters when the checkout itself is deep.
   - Enable machine-wide long-path support (Administrator PowerShell):
     ```powershell
     reg add "HKLM\SYSTEM\CurrentControlSet\Control\FileSystem" /v LongPathsEnabled /t REG_DWORD /d 1 /f
     git config --system core.longpaths true
     ```
     (Equivalent Group Policy: *Computer Configuration > Administrative Templates > System > Filesystem > Enable Win32 long paths*.)
   - Also keep the checkout and output roots short, e.g. `C:\Apps\crpa` for code and a short `DJANGO_DOWNLOAD_DIR` such as `C:\Automation` (or `D:\Automation`).
   - Reboot or restart Python/Explorer after changing long-path settings.
4. **Install dependencies and Playwright Chromium.**
   ```powershell
   cd C:\Apps\crpa
   py -3.13 -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   .\.venv\Scripts\python.exe setup_browsers.py
   ```
   - Always use `setup_browsers.py` rather than bare `playwright install chromium`: it sets `PLAYWRIGHT_BROWSERS_PATH` so Chromium lands in `cr_process_automation\pw-browsers\chromium-*`, where `dashboard/__init__.py` looks for it at import time. Without a `chromium-*` folder, Django import fails with `FileNotFoundError`.

### 4.2 Linux LTS (Ubuntu 20.04 / 22.04 / 24.04, RHEL / Rocky 8 / 9)

**Python 3.13+ note:** none of these LTS releases ships Python 3.13 as its default
`python3` (Ubuntu 20.04 = 3.8, 22.04 = 3.10, 24.04 = 3.12; RHEL/Rocky 8/9 default or
AppStream builds are 3.9–3.12). Install Python 3.13+ via **`uv`** (simplest across
all five distros), deadsnakes (Ubuntu), or python.org source build.

```bash
# Option A: uv (works identically on Ubuntu, RHEL and Rocky without changing system python)
curl -LsSf https://astral.sh/uv/install.sh | sh
uv python install 3.13
uv venv --python 3.13 .venv

# Option B (Ubuntu 20.04 / 22.04 / 24.04): deadsnakes PPA
sudo apt-get update
sudo apt-get install -y software-properties-common
sudo add-apt-repository -y ppa:deadsnakes/ppa
sudo apt-get install -y python3.13 python3.13-venv python3.13-dev
python3.13 -m venv .venv
```

System packages and Python dependencies:

```bash
# Ubuntu 20.04 / 22.04 / 24.04
sudo apt-get update
sudo apt-get install -y build-essential libssl-dev libpq-dev libsqlite3-dev xvfb
. .venv/bin/activate
python -m pip install -r requirements.txt
python setup_browsers.py
python -m playwright install-deps chromium    # installs Chromium shared libraries on Ubuntu/Debian

# RHEL / Rocky Linux 8 / 9
sudo dnf install -y gcc openssl-devel libpq-devel sqlite-devel xorg-x11-server-Xvfb
. .venv/bin/activate
python -m pip install -r requirements.txt
python setup_browsers.py
# `playwright install-deps` targets Debian/Ubuntu. On RHEL/Rocky install Chromium libs directly:
sudo dnf install -y nss atk atspi2-atk cups-libs libdrm libgbm libxkbcommon \
  libXcomposite libXdamage libXrandr libXfixes libXext libX11 libxcb mesa-libgbm \
  alsa-lib pango cairo libXcursor libXi gtk3
```

> `psycopg2-binary` (in `requirements.txt`) ships manylinux wheels for Python 3.13,
> so compiling `psycopg2` from source (and needing `pg_config`/`libpq-devel`) is
> normally unnecessary. `libpq-devel` is only required if you force a source build.

**Headed Chromium / Xvfb:** automation launches a **non-headless** Chromium.
On a headless Linux server without a desktop session, run via `./start.sh`, which
automatically re-executes the server under `xvfb-run -a` when `DISPLAY` is unset
(set `NO_XVFB=1` to disable the wrapper). If running `wsgi_app.py` or `asgi_app.py`
directly, use `xvfb-run -a python wsgi_app.py ...` or run a persistent `Xvfb` display.

### 4.3 macOS 11+ (best effort)

```bash
# Install Python 3.13+ 64-bit universal2 from python.org or via uv/Homebrew
python3.13 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python setup_browsers.py
./start.sh
```

- macOS 11+ satisfies `platform_check.py` with verdict `SUPPORTED-WITH-NOTES` (exit `0`).
- Only web-dashboard/HTTP workflows are expected to behave similarly to Linux; Outlook native messaging bridge, `pywin32` integrations and NIAM desktop flows are Windows-specific. See [Known limitations](#7-known-limitations) for the Chromium path caveat.

### 4.4 Firewall ports

Open **only** the ports you actually expose to clients, and restrict them to trusted subnets where possible.

| Port | Protocol | Purpose | Exposure guidance |
| --- | --- | --- | --- |
| **9000** | TCP | **WSGI** HTTP server — `python wsgi_app.py` (Waitress on Windows, Gunicorn `gthread` on Linux) or `./start.sh` / `start.bat` | Allow inbound from trusted client subnets if users connect directly to the app. Bind `127.0.0.1` instead when behind nginx / a reverse proxy on the same host. |
| **9001** | TCP | **ASGI** HTTP + WebSockets — `python asgi_app.py` (Daphne, Uvicorn fallback) | Open inbound **only** when running the ASGI server for realtime WebSocket updates (team availability, mail queue). Do not point clients at both 9000 and 9001 for the same session; pick one entry point or route through a reverse proxy. |
| **8765** | TCP | **Loopback Outlook helper ONLY** — `http://127.0.0.1:8765` (`outlook_bridge/local_helper/helper.py`), runs on each **client PC** | **Do NOT open port 8765 in the server/network firewall.** The helper binds to `127.0.0.1` only (hardcoded, not env-overridable to `0.0.0.0`) and serves browser requests on the local PC. Loopback traffic does not traverse external firewall rules. |

Windows Defender Firewall examples (Administrator PowerShell) — scoped to an internal subnet:

```powershell
# Allow WSGI (9000) from an internal subnet only
New-NetFirewallRule -DisplayName "CR Automation WSGI 9000" -Direction Inbound `
  -Protocol TCP -LocalPort 9000 -Action Allow -RemoteAddress 10.0.0.0/8 -Profile Domain

# Optional: allow ASGI/WebSockets (9001) only if running asgi_app.py for clients
New-NetFirewallRule -DisplayName "CR Automation ASGI 9001" -Direction Inbound `
  -Protocol TCP -LocalPort 9001 -Action Allow -RemoteAddress 10.0.0.0/8 -Profile Domain

# DO NOT add an inbound firewall rule for 8765 - it is a 127.0.0.1 loopback-only client helper.
```

For PostgreSQL, never open 5432/5433 to the public internet. Restrict them to
application hosts (or keep them on `127.0.0.1` when co-located).

## 5. Service deployment hints

### Keep to ONE worker process

`wsgi_app.py` defaults to `WSGI_WORKERS=1` (`--workers 1`) on purpose: per-user
task state lives in memory (`RUN_REGISTRY`) and Playwright tasks run in background
threads. Multiple worker *processes* split that state and break dashboard polling.
Scale concurrency with threads (`--threads`, `WSGI_THREADS`, default 8) or ASGI
coroutines, not multiple worker processes.

### Windows — Task Scheduler (interactive session recommended for headed Chromium)

Because Playwright launches a **non-headless** browser and some tasks use desktop
keyboard hooks (`keyboard`), Windows **Session 0 services** (non-interactive
background sessions) can fail to render/automate Chromium windows.

Preferred Task Scheduler configuration:
- **General:** run as the dedicated automation user account; select **Run only when user is logged on** when desktop/browser automation is used (and configure Windows auto-logon for that service account on a dedicated console/RDP session if unattended boot is required). Use *Run whether user is logged on or not* only for pure HTTP workloads that never drive headed UI.
- **Triggers:** *At startup* (or *At log on* of the automation user), delay 30s if waiting on PostgreSQL/network.
- **Actions:**
  - **Program/script:** `C:\Apps\crpa\.venv\Scripts\python.exe`
  - **Add arguments (WSGI on port 9000):** `wsgi_app.py --migrate --collectstatic --host 0.0.0.0 --port 9000 --threads 8`
    (or ASGI on 9001: `asgi_app.py --migrate --collectstatic --host 0.0.0.0 --port 9001`)
  - **Start in (working directory):** `C:\Apps\crpa`
- **Settings:** uncheck *Stop the task if it runs longer than*, set *If the task fails, restart every* 5 minutes, and allow *Run task as soon as possible after a scheduled start is missed*.

Equivalent `schtasks` sketch (run at logon in the interactive session):

```powershell
schtasks /Create /TN "CRProcessAutomation-WSGI" /SC ONLOGON /RL HIGHEST /F `
  /TR "\"C:\Apps\crpa\.venv\Scripts\python.exe\" wsgi_app.py --host 0.0.0.0 --port 9000 --threads 8"
# Set the task's working directory via the Task Scheduler GUI ("Start in": C:\Apps\crpa)
# or wrap with: cmd /c "cd /d C:\Apps\crpa && .venv\Scripts\python.exe wsgi_app.py --host 0.0.0.0 --port 9000"
```

### Windows — NSSM (Non-Sucking Service Manager)

NSSM is convenient for automatic restarts and log capture, but runs in **Session 0**
unless the service's *Log On* tab is configured with an interactive user account
(and even then Windows services cannot show UI on the user's desktop from Session 0).
Use NSSM for HTTP-only serving, or prefer Task Scheduler in an interactive logon
session for headed-browser tasks.

```powershell
# Run in an elevated PowerShell from the repo root (C:\Apps\crpa)
$root = "C:\Apps\crpa"
nssm install CRProcessAutomation "$root\.venv\Scripts\python.exe" "wsgi_app.py --host 0.0.0.0 --port 9000 --threads 8"
nssm set CRProcessAutomation AppDirectory "$root"
nssm set CRProcessAutomation AppEnvironmentExtra `
  "DB_BACKEND=sqlite" "DJANGO_DEBUG=False" "PYTHONIOENCODING=utf-8"
nssm set CRProcessAutomation AppStdout "$root\logs\service-stdout.log"
nssm set CRProcessAutomation AppStderr "$root\logs\service-stderr.log"
nssm set CRProcessAutomation AppRotateFiles 1
nssm set CRProcessAutomation AppRotateBytes 10485760
nssm set CRProcessAutomation Start SERVICE_AUTO_START
nssm start CRProcessAutomation
# For ASGI on port 9001, substitute arguments: "asgi_app.py --host 0.0.0.0 --port 9001"
# Stop/remove: nssm stop CRProcessAutomation ; nssm remove CRProcessAutomation confirm
```

Also create `cr_process_automation\dashboard\.env` (loaded by `settings.py` via
`load_dotenv`) with `DJANGO_SECRET_KEY`, `DJANGO_ALLOWED_HOSTS`, database settings,
and other secrets so they are not stored in service command lines.

### Linux — systemd

The `EnvironmentFile` below points at `cr_process_automation/dashboard/.env`
(note: systemd `EnvironmentFile` wants plain `KEY=value` lines without shell
`export` statements or surrounding quotes that you do not want included).

**WSGI unit — `/etc/systemd/system/cr-wsgi.service`:**

```ini
[Unit]
Description=CR Process Automation (WSGI, port 9000)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=crapp
Group=crapp
WorkingDirectory=/opt/cr_process_automation
EnvironmentFile=-/opt/cr_process_automation/cr_process_automation/dashboard/.env
Environment=DB_BACKEND=sqlite
Environment=WSGI_WORKERS=1
Environment=PYTHONIOENCODING=utf-8
# Wrap in xvfb-run when there is no desktop DISPLAY (headed Chromium):
ExecStart=/usr/bin/xvfb-run -a /opt/cr_process_automation/.venv/bin/python wsgi_app.py --migrate --collectstatic --host 0.0.0.0 --port 9000 --workers 1 --threads 8
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

**ASGI unit — `/etc/systemd/system/cr-asgi.service`** (use instead of `cr-wsgi.service` on port 9001, or alongside it on separate ports with the WebSocket caveat below):

```ini
[Unit]
Description=CR Process Automation (ASGI/WebSockets, port 9001)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=crapp
Group=crapp
WorkingDirectory=/opt/cr_process_automation
EnvironmentFile=-/opt/cr_process_automation/cr_process_automation/dashboard/.env
Environment=DB_BACKEND=sqlite
Environment=PYTHONIOENCODING=utf-8
ExecStart=/usr/bin/xvfb-run -a /opt/cr_process_automation/.venv/bin/python asgi_app.py --migrate --collectstatic --host 0.0.0.0 --port 9001
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

Enable and inspect:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now cr-wsgi.service        # or cr-asgi.service
sudo systemctl status cr-wsgi.service
sudo journalctl -u cr-wsgi.service -f
```

Notes:
- Running WSGI on 9000 and ASGI on 9001 *simultaneously* against the same database starts **two separate Python processes**, each with its own in-memory `RUN_REGISTRY` and `InMemoryChannelLayer`. Prefer **one** serving process per instance (choose `wsgi_app.py` for plain HTTP, `asgi_app.py` for WebSockets + HTTP), and use an nginx reverse proxy with sticky/single upstream routing if TLS termination is needed. If splitting web vs task workers, externalize state (shared database/Redis via `CHANNEL_REDIS_URL`) first.
- With Gunicorn on Linux, `WSGI_TIMEOUT` defaults to 120s in `wsgi_app.py`; raise `--timeout` / `WSGI_TIMEOUT` (e.g. 600) for long synchronous export endpoints or rely on async task runs.

## 6. Database matrix

Backend selection is controlled by `DB_BACKEND` (or alias `DJANGO_DB_BACKEND`) and
resolved in `cr_process_automation/db_backend.py` (`resolve_backend()`).

| Backend | `DB_BACKEND` value | Docker required? | Python driver / deps | When to use | How it works |
| --- | --- | --- | --- | --- | --- |
| **SQLite** (default fallback) | `sqlite` (also selected by `auto` when Docker Engine is unreachable) | **No** (Docker is never contacted) | Python stdlib `sqlite3` (bundled with Python) | Single-server deployments, small/medium team concurrency, offline/VM hosts without Docker | Uses `cr_process_automation/db.master.sqlite3` with `journal_mode=WAL`, `synchronous=NORMAL`, `transaction_mode=IMMEDIATE`, `timeout=60`. Both `default` and `replica` connections point to the **same** file. |
| **PostgreSQL** (production) | `postgresql` (also selected by `auto` when Docker Engine is reachable) | **Optional** — only for the bundled Compose DB containers | `psycopg2-binary` (`import psycopg2`), plus a reachable PostgreSQL server | Production / higher concurrent write load, or when streaming replication is required | Uses `django.db.backends.postgresql` for `default` and `replica` with settings from `DB_*` env vars. |
| **Auto** | `auto` (default when `DB_BACKEND` is unset) | Optional | Both | Dev laptops only | Probes Docker Engine (`docker info`); if reachable uses PostgreSQL, else falls back to SQLite. **Set `sqlite` or `postgresql` explicitly in production** so an unrelated Docker daemon state never flips the database. |

### SQLite operations

```bash
cd cr_process_automation
# Windows PowerShell: $env:DB_BACKEND="sqlite"
export DB_BACKEND=sqlite
python manage.py migrate
python manage.py loaddata sync_data.json   # initial dataset, when needed
```

Back up `db.master.sqlite3` cleanly (use `manage.py` / SQLite online backup or stop
the app first rather than copying only the `.sqlite3` file mid-write while WAL files
`db.master.sqlite3-wal` exist).

### PostgreSQL operations — two topologies

Docker is **optional**: it is used only if you choose the bundled Docker Compose
database stack. A native/external PostgreSQL server (bare metal, Hyper-V/VM guest,
or cloud RDS-like instance) requires **no Docker at all**.

**Option A — Bundled Docker Compose master/replica (`postgres:16`):**
- Compose file: `cr_process_automation/docker-compose.yml` (services `db-master` on host port `5432`, `db-replica` on host port `5433`).
- Manage from `cr_process_automation/`:
  ```bash
  python db_start.py --db postgresql    # starts Compose DB stack, waits for health
  python db_stop.py
  ```
- Set `DB_BACKEND=postgresql` in `.env` so the app never silently falls back to SQLite.
- **Security:** `docker-compose.yml` ships default development credentials (`POSTGRES_USER`/`POSTGRES_PASSWORD`); override them via environment/`.env` before exposing on a real network and update `DB_USER`/`DB_PASSWORD` to match. Restrict published ports to localhost or trusted app hosts.

**Option B — External PostgreSQL (recommended on Windows Server / VMs without Docker):**
- Set `DB_BACKEND=postgresql` and connection variables (read in `settings.py`):

| Env var | Default | Purpose |
| --- | --- | --- |
| `DB_NAME` | `master_db` | Primary database name |
| `DB_USER` | *(none)* | Database user |
| `DB_PASSWORD` | *(none)* | Database password |
| `DB_HOST` | `127.0.0.1` | Primary host |
| `DB_PORT` | `5432` | Primary port |
| `DB_NAME_REPLICA` | `DB_NAME` | Replica database name |
| `DB_USER_REPLICA` / `DB_PASSWORD_REPLICA` | `DB_USER` / `DB_PASSWORD` | Replica credentials |
| `DB_HOST_REPLICA` | `127.0.0.1` | Replica host (defaults to `127.0.0.1`, not `DB_HOST` — **set this explicitly** for external PostgreSQL!) |
| `DB_PORT_REPLICA` | `5433` | Replica port (defaults to `5433` — **set `DB_PORT_REPLICA=5432`** if your external instance has no separate replica listener) |

- `CoWRouter` (`cr_process_automation.routers.CoWRouter`) routes reads across `default`/`replica`; migrations run on `default`.
- Initialize schema and seed data:

```bash
cd cr_process_automation
python manage.py migrate
python manage.py loaddata sync_data.json
```

- `scripts/postgres_vm_setup.py` in the repo can automate a Hyper-V Ubuntu VM PostgreSQL 16 setup (run its `check`/`roadmap` read-only modes first).

## 7. Known limitations

1. **Windows browser path layout on macOS:** `dashboard/__init__.py` builds `BROWSER_PATH` using `chrome-win64/chrome.exe` on Windows and `chrome-linux64/chrome` on *every* other platform. On macOS, Playwright's Chromium layout differs, so `BROWSER_PATH` will point to a non-existent path unless overridden; tasks that rely on `BROWSER_PATH` need macOS-specific adjustment or Playwright's default browser resolution. This is a major reason macOS is **best effort**.
2. **Playwright Chromium directory is mandatory at import time:** `dashboard/__init__.py` raises `FileNotFoundError` if `cr_process_automation/pw-browsers/chromium-*` does not exist. Run `python setup_browsers.py` after cloning (or create the gitignored folder for non-browser checks such as `manage.py check`).
3. **Headed Chromium on servers:** automation launches non-headless Chromium. Headless Linux hosts need Xvfb (`DISPLAY` or `xvfb-run`). Windows Session 0 services (NSSM / Task Scheduler "Run whether user is logged on or not") can break visible browser automation or global keyboard hooks — use an interactive user session (Task Scheduler "Run only when user is logged on") when desktop automation matters.
4. **Single-process in-memory state:** task run registry, region locks context and default `InMemoryChannelLayer` assume one application process. Keep Gunicorn at `--workers 1` (default); use threads or a single ASGI process. Running `wsgi_app.py` and `asgi_app.py` at once splits in-memory state unless externalized.
5. **Windows-only integrations:** Microsoft Outlook native messaging bridge, `pywin32` COM helpers, and certain desktop automation flows only run on Windows.
6. **Store Python / 32-bit Python:** unsupported (`platform_check.py` exits `1` on 32-bit or Python < 3.13).
7. **Reverse proxy / nginx port mismatch:** `deploy/nginx.conf` and some legacy docs use `127.0.0.1:8000`, whereas `wsgi_app.py` defaults to `0.0.0.0:9000`. Always pass `--port` explicitly (e.g. `--port 9000`, or `--port 8000` to match the sample nginx upstream) and set `DJANGO_BEHIND_PROXY=True` plus `DJANGO_CSRF_TRUSTED_ORIGINS` when behind nginx TLS. See [`SECURITY.md`](SECURITY.md) for hardening.
