# Architecture and Design

This document describes the CR Process Automation app end to end: what it does
(**features**), how it is structured (**architecture**), the **high-level design
(HLD)** that shapes it, and the **low-level design (LLD)** of every subsystem.
For day-to-day operations see [`TEAM_HANDOVER.md`](TEAM_HANDOVER.md), for
endpoint routing and backend internals see
[`TECHNICAL_BACKEND.md`](TECHNICAL_BACKEND.md), and for theme/asset behaviour
see [`FRONTEND_UI.md`](FRONTEND_UI.md).

## 1. System overview

A Django web application that automates the Change Request (CR) process for a
PS-Core operations team. Users log in, pick an execution night and one or more
regions (north/west/east/south), and start automation tasks that drive the
BMC Remedy (ITSM) and NIAM portals through Playwright: CR hygiene checks, plan
file downloads, MOP attachment/approval validation, and NIAM ticket generation.
Results are written as per-region Excel/zip artefacts under a shared download
tree, consolidated per user on download, and surfaced through status badges, a
per-user log panel, and editable data pages (Region CRs, NIAM Template
Database, Night Execution).

The server is a **single process with many threads**: per-user task state
lives in memory (`RUN_REGISTRY`), so the launcher pins `WSGI_WORKERS=1`.

![Home hub in dark theme](images/home.png)

```mermaid
flowchart TB
    subgraph Client
        Browser["User browser"]
        Outlook["Desktop Outlook"]
    end
    subgraph Server["Django server (single process, many threads)"]
        Views["Views / JSON APIs"]
        Registry["RUN_REGISTRY"]
        Workers["Task worker threads"]
        DB[("SQLite / PostgreSQL<br/>default + replica")]
    end
    Portals["ITSM / NIAM portals"]
    Helper["Outlook local helper :8765"]

    Browser --> Views
    Views --> Registry
    Registry --> Workers
    Views --> DB
    Workers --> Portals
    Workers --> DB
    Browser --> Helper
    Helper --> Outlook
```

## 2. Features

- **CR Planning workbench** — date + region filters with live per-region CR
  counts, an on-demand task table (Start buttons, status badges, download
  links), and a per-user log panel.
- **On-demand, per-user isolated automation** — every Start click runs in a
  background thread with a *fresh private copy* of the task module, its own
  runtime, logs, and ITSM browser session. Simultaneous users never share
  state, and a second start of the same task is refused while it is active.
- **Interactive ITSM / NIAM authentication** — password, OTP, and Microsoft
  MFA prompts open guarded iframes keyed by `run_key`; stale prompts are
  rejected and every submission is matched to the live run.
- **Region-aware execution** — the checked regions persist for the whole
  session; a DB-backed lock per region (TTL + 3 s heartbeat on every page)
  keeps two users from working the same region, and every save endpoint
  re-checks ownership server-side.
- **Per-region outputs, per-user downloads** — tasks 2–5 write one file per
  selected region (only that region's CRs inside); the Download button
  consolidates them into a file/zip under
  `Users/<username>/{date}/<Task-Name>/`, named with the regions joined by
  `and`.
- **Editable data pages** — Region CRs and the NIAM Template Database are
  gated by role + selection + locks; rows missing region or circle can be
  completed by any logged-in user until both values are saved.
- **Coloured CR-Wise Status** — Success (green), Unsuccess/Failed (red), and
  Pending (amber) cells in both themes.
- **Night Execution** — executors see only their own CRs inside the persisted
  region selection, with task buttons gated server-side.
- **Per-user logging** — every line carries `[username]` and a timestamp, is
  shown only for the logged-in user, and is mirrored to
  `logs/user_logs/<username>.log`.
- **Session security** — DB-backed sessions with a real idle timeout; logout
  (explicit or idle) clears runtimes, region locks, and the selection.
- **Role-based module access** — a linear role hierarchy (Executor <
  Night-SPOC < Validator < Admin) and one `NAV_SECTIONS` registry gate every
  page and module-owned API server-side (see [`ROLE_ACCESS.md`](ROLE_ACCESS.md)).
- **Team Management** — daily per-member availability (Available/Absent/
  Buffer/Training) with Validator+ entry page, analysis page, and realtime
  WebSocket updates (see [`TEAM_AVAILABILITY.md`](TEAM_AVAILABILITY.md)).
- **Mail service** — Outlook mail queue sent through the user's own Outlook
  client via `outlook_bridge/`, plus a Mail ID recipient database
  (see [`MAIL_SERVICE.md`](MAIL_SERVICE.md)).
- **Dead-row cleanup** — deactivated copy-on-write rows are purged on a
  7-day cadence (keep the newest inactive version per CR for revert).
- **Cross-platform single launcher** — Gunicorn on Linux/WSL2, Waitress on
  Windows, WhiteNoise statics, and a light/dark theme.

## 3. Architecture

### 3.1 Deployment view

| Concern      | Choice                                                                                                                                                            |
| ------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| WSGI server  | Gunicorn (`gthread`) on Linux/macOS, Waitress (threaded) on Windows; both via `wsgi_app.py`, always **one worker process** (`WSGI_WORKERS=1`).        |
| Static files | WhiteNoise served from Django; nginx optional (TLS/caching) in production.                                                                                        |
| Database     | PostgreSQL master + replica via Docker Compose when the Docker Engine is reachable, otherwise local SQLite (`db.master.sqlite3`); `DB_BACKEND` forces either. |
| Automation   | Playwright Chromium (non-headless; `xvfb-run` on headless Linux), driven from background threads.                                                               |
| Realtime     | Channels/Daphne (`cr_process_automation/asgi.py`): WebSockets for team availability and mail queue status; `InMemoryChannelLayer` by default, `channels_redis` when `CHANNEL_REDIS_URL` is set. WSGI still serves HTTP; the frontend falls back to polling. |
| Clock        | All task state and artefacts are keyed by the user-selected execution night plus a per-task date label.                                                           |

### 3.2 Component diagram

```text
 Browser  (base_main.html shell + one template per tab; theme.js light/dark;
           dashboard.js polls /api/task/dashboard-data/ every 500 ms;
           region_locks.js renews region locks every 3 s on every page)
     │  HTTP / JSON
     ▼
 Django (single WSGI process)
     ├─ views/urls: pages · start_task · task_dashboard_data
     │              download_task_output · region-lock + selection APIs
     │              password/OTP/MFA iframes
     ├─ RUN_REGISTRY: (user_id, task_id) → runtime (run_key, events, logs)
     └─ task threads: load_fresh_module() → run_task(...)
              │
              ├──────────────────────┬─────────────────────────────┐
              ▼                      ▼                             ▼
  Playwright               Region subsystem             File outputs
  (ITSM / NIAM)            selected_regions (session)   HOST_DOWNLOAD_FOLDER
  per-run session files;   RegionLock (DB, TTL 120 s)    {date}/CR_Hygiene_Checks/{region}/CR_Hygiene_Checks_{region}.xlsx
  password/OTP events      .task_status markers          {date}/BPMS_CR_Hygiene_Checks/{region}/BPMS_CR_Hygiene_Checks_{region}.xlsx
  via guarded iframes      (AND-reduced badges)          {date}/Plan_Files_Download/{region}/{CR}_{Circle}/…
                           region_paths ·                {date}/MOP_Attachment_Approvals/{region}/MOP_Attachment_Approval_status_{region}.xlsx
                           consolidated_downloads        Users/<username>/{date}/<Task-Name>/… (on download)
              │
              ▼
  PostgreSQL master + replica (SQLite fallback when Docker is absent)
    CoW models: MasterCRDatabase · SelectedDateTable · CRWiseStatus
    Run state:  TaskRun · TaskLog · RegionLock · UserManagement
```

### 3.3 Layers

| Layer            | Responsibility                                                                                                                                                                                                                                               |
| ---------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Presentation     | `base_main.html` shell + per-tab templates; `dashboard.js` 500 ms polling and auth overlay; `region_locks.js` lock heartbeat and selection sync; `theme.js` light/dark.                                                                              |
| Web / API        | `dashboard/views.py` and sub-app views: pages, task start/status, downloads, region selection and locks, NIAM workflows, and `run_key`-guarded auth iframes.                                                                                             |
| Task runtime     | `utils/task_runtime.py`: `RUN_REGISTRY` keyed by `(user_id, task_id)`, `begin_if_idle()` double-start guard, `load_fresh_module()` for private module globals per run, `TaskRun`/`TaskLog` persistence.                                        |
| Automation       | `dashboard/task_modules/*`: Playwright drives ITSM/NIAM in sequential batches with one session per account; password/OTP waits on `pwd_event`/`otp_event`.                                                                                             |
| Region subsystem | `utils/selected_regions.py` (session selection), `RegionLock` model (TTL + heartbeat), `utils/region_status.py` (AND-reduced markers), `utils/region_paths.py` + `utils/consolidated_downloads.py` (per-region paths and per-user consolidations). |
| Data             | Copy-on-write models write to `default` (master) and sync to `replica`; `db_backend.py` picks PostgreSQL (Docker) or SQLite automatically.                                                                                                             |

## 4. High-level design (HLD)

### 4.1 Design principles

1. **One process, many threads.** In-memory per-user state (`RUN_REGISTRY`,
   Night Execution `_JOBS`) requires `WSGI_WORKERS=1`; scale with threads.
2. **Isolation by construction.** Each task run gets a fresh module copy, a
   private runtime, its own ITSM session file, and a `TaskRun` owned by the
   user's session — no cross-user leakage is possible by design.
3. **Region first.** The user's persisted region selection drives everything:
   task scope, artefact layout, edit permissions, and lock ownership.
4. **Server-side authorization everywhere.** The UI hints (disabled tabs,
   read-only cells) are conveniences only; every start/save/download endpoint
   re-validates roles, selection, and locks against the session.
5. **Readiness is a filesystem fact.** A download is offered only when the
   artefact exists for *all* selected regions — no status guessing.

### 4.2 Task execution flow

1. The user picks a date + regions on CR Planning; the selection persists for
   the session and clicking a region acquires its lock.
2. `start_task` validates date/regions/locks, records a `TaskRun`, and spawns
   an isolated runner thread.
3. The runner loads a fresh module copy and executes `run_task(...)` with
   Playwright; ITSM credentials arrive through `run_key`-guarded iframes.
4. Tasks 2–5 write one artefact per selected region; tasks 1 and 9 fan their
   single artefact out to every selected region; per-region status markers are
   published.
5. The CR Planning badge AND-reduces the markers, and the Download button
   appears once every selected region has its file.
6. Clicking Download builds the consolidated file/zip under
   `Users/<username>/{date}/<Task-Name>/` and streams it to the user.

## 5. Low-level design (LLD)

### 5.1 Task runtime (`utils/task_runtime.py`, `views.start_task`)

- `RUN_REGISTRY` is an `RLock`-guarded map of `(user_id, task_id) → runtime`.
  `begin_if_idle()` atomically checks the task is idle (status not in
  `ACTIVE_RUN_STATUSES` = Running / Waiting for OTP / Waiting for Password /
  Waiting for Sign-in Approval) and installs a new runtime; a second start
  gets `"Task Already Running"`.
- `make_runtime()` builds the runtime dict: `run_key` (uuid4 hex), `status`,
  `logs` (`UserLogList`), `pwd_event`/`otp_event` (`threading.Event`, created
  once), auth/notice/alert flags, `username`, `user_id`, `selected_date`,
  `regions`, `task_run_id`, and download fields.
- `load_fresh_module()` re-executes the task module under the name
  `_cr_run_<uuid>`, so module-level globals (`glogs` queues, CR dictionaries)
  are private to the run; the name is popped from `sys.modules` in the
  runner's `finally`.
- `_runner()` calls
  `run_task(request, task, runtime, GLOBAL_LOGS=runtime["logs"], timestamp_fn, selected_date, user_email, user_name, regions)`,
  interprets the result dict (`status`, `message`, `download_ready`,
  `download_name`, `counts`), publishes region status markers, applies the
  fan-out only for tasks 1/9, and finalizes the `TaskRun` row.
- DB writes made *from* a Playwright thread go through a dedicated
  `_TASK_DB_WRITERS` thread pool (`_write_on_db_thread`): the sync Playwright
  API runs an asyncio loop in that thread, which Django's ORM blocks.
- Threads are daemons named `task-{task_id}-user-{user_id}-{run_key[:8]}`.
- `logout_view()` and the idle middleware call
  `RUN_REGISTRY.clear_all_for_user(user_id)` so state never outlives a session.

### 5.2 Authentication contract

- `TASKS_REQUIRING_AUTH = {1, 2, 3, 4, 5}` (ITSM). NIAM tasks use
  notice/alert fields and their own per-run session files instead.
- A task that needs credentials sets `runtime["password_required"]` or
  `otp_required`, publishes the flags through
  `GET /api/task/dashboard-data/`, and blocks on `pwd_event`/`otp_event`.
- The frontend opens an iframe (`iframe_password` / `iframe_otp`) whose URL and
  hidden form carry `run_key`. `submit_password()` / `submit_otp()` resolve
  `RUN_REGISTRY.get(user_id, task_id, run_key)` — stale or foreign run keys
  are rejected — then store the secret, clear the flag, and set the event.
- ITSM browser state is per run: `itsm_session_<run_key>.json`; tasks log in,
  work, and log out sequentially per ITSM account, protected by a per-account
  lock so simultaneous users never fight over one Remedy session.

### 5.3 Region subsystem

**Selection (`utils/selected_regions.py`).** The exact checked set is stored in
`request.session["selected_regions"]` and replaced on every change.
`parse_regions()` keeps only the known keys (`north`, `west`, `east`,
`south`) preserving order; `effective_regions(request, requested)`
intersects a query string with the persisted selection — a hand-edited URL can
narrow but never widen. Logout and idle timeout flush the session, clearing
the selection. A context processor exposes it to every template
(`{{ selected_regions|json_script:"selected-regions-data" }}`).

**Locks (`RegionLock` model + `region_locks.js`).** One row per region:
`region` (unique), `locked_by` (user FK), `session_key`, `expires_at`.
`REGION_LOCK_TTL_SECONDS = 120`; expired rows are purged lazily.
`_acquire_single_region_lock()` uses `select_for_update()` plus an
`IntegrityError` savepoint retry, so simultaneous acquires cannot both win.
Endpoints: acquire / release / status (`/api/region-locks/...`). The client
`region_locks.js` is loaded by `base_main.html` and heartbeats every 3000 ms
on every page: it renews the checked checkboxes on CR Planning,
`window.getRegionLockRegions()` on Region CRs/NIAM, and the persisted
`window.SELECTED_REGIONS` elsewhere — so navigating between pages never
releases a lock. Locks are released only by an explicit uncheck, logout, or
idle timeout (a browser close expires via TTL). `syncPersistedSelection()`
reconciles the checkboxes after the async selection fetch under the same
suppress flag as the lock map, so restore and heartbeat never fight (this
used to flicker the checkboxes for simultaneous users).

**Status markers (`utils/region_status.py`).** Each run writes
`HOST_DOWNLOAD_FOLDER/.task_status/<task>/<date>/<region>.json` with
`{"status": "Running"|"Completed"|"Failed"}`. The CR Planning badge
AND-reduces them: `Failed` if any region failed, `Completed` only if every
region completed, legacy artefact fallback to `Completed`, else `Pending`.

### 5.4 Outputs: per-region artefacts and consolidated downloads

**Per-region artefacts (`utils/region_paths.py`).**

| Task | Env template                                   | Resolved layout                                                                              |
| ---- | ---------------------------------------------- | -------------------------------------------------------------------------------------------- |
| 1    | `RAW_REPORT_DOWNLOAD_FOLDER`                 | `{date}/Raw_Report_to_Template/{region}/`                                                  |
| 2    | `CR_HYGIENE_CHECKS_FILE`                     | `{date}/CR_Hygiene_Checks/{region}/CR_Hygiene_Checks_{region}.xlsx`                        |
| 3    | `PLAN_FILES_DOWNLOAD_FOLDER`                 | `{date}/Plan_Files_Download/{region}/{CR}_{Circle}/Install Plans\|Test Plans\|Backout Plans` |
| 4    | `BPMS_CR_HYGIENE_CHECKS_FILE`                | `{date}/BPMS_CR_Hygiene_Checks/{region}/BPMS_CR_Hygiene_Checks_{region}.xlsx`               |
| 5    | `MOP_ATTACHMENT_CR_APPROVAL_VALIDATION_FILE` | `{date}/MOP_Attachment_Approvals/{region}/MOP_Attachment_Approval_status_{region}.xlsx`     |

Every task owns a folder and each selected region gets a subfolder inside it,
so no region folders are created at the date root.

`REGION_TASK_IDS = (1, 2, 3, 4, 5, 9)`; tasks 2–5 write per-region files
themselves (each containing only that region's CRs, filtered by the
`Region` column of `SelectedDateTable`), while
`REGION_FANOUT_TASK_IDS = (1, 9)` rely on `publish_region_output()` copying
the single artefact into every selected region folder.
`all_region_files_ready()` is the download AND-gate. For task 3 a region
folder counts as ready as soon as it exists: the task creates one for every
selected region up front, and an empty folder is the valid result for a
region with no CRs, so it must not hide the Download button.

**Consolidated downloads (`utils/consolidated_downloads.py`).** Built on
demand by `download_task_output` when every selected region is ready:

- Tasks 2/4/5: merge the per-region workbooks into one file. Worksheet names:
  `Non_BPMS_CR_Hygiene_Checks` (2), `BPMS_CR_Hygiene_Checks` (4),
  `MOP Attachment and CR Approval` (5). A missing region file fails the build
  rather than producing a partial consolidation. The merge is done with
  openpyxl: the first region's sheet is the base (header styling, column
  widths, merged cells) and later regions append their rows with cell styles,
  fills, borders, alignment and row heights copied, so the merged sheet keeps
  the formatting of the per-region files.
- Task 3: zip the `{CR}_{Circle}` folder trees found directly inside the
  selected region folders, hierarchy intact, adding explicit directory
  entries.
- Target: `HOST_DOWNLOAD_FOLDER/Users/<username>/{date}/<Task-Name>/`
  (`USER_TASK_FOLDER_NAMES`: `CR Hygiene Checks`,
  `Install_Test_Plan_Downloads`, `BPMS CR Hygiene Checks`,
  `MOP_Attachment_Approvals`), file named
  `<prefix>_<regions joined with 'and'>.ext`, e.g.
  `CR_Hygiene_Checks_north_and_west.xlsx`.

`download_task_output()` resolves three paths in order: the consolidated
user output (tasks 2–5), the shared region artefact (tasks 1/9), and the
private `MEDIA_ROOT/task_runs/<run_key>/` copy — the latter only for the
requesting user's own `TaskRun`. Every served path must resolve under
`HOST_DOWNLOAD_FOLDER` or that private run directory.

### 5.5 Data layer and persistence

- **Copy-on-write.** `CoWModel` adds `is_active`, `version`,
  `parent_reference`; `save()` pins writes to `default` and wraps them in
  `transaction.atomic(using="default")`. Updates deactivate the old row and
  insert a new version (`utils/cow_helpers.deactivate_record`), then trigger
  the master→replica sync. Reads normally use `replica`.
- **Models.** `UserManagement` (roles `Admin` / `Validator` / `Night-SPOC` /
  `Executor`, unique email and `employee_signum`, NIAM credentials),
  `MasterCRDatabase` / `SelectedDateTable` (mirror of the selected night) /
  `CRWiseStatus` (per-CR task statuses), `AutomationTask`, `TaskRun`,
  `TaskLog`, `RegionLock`, and the NIAM tables.
- **Run state.** `TaskRun` (`task` FK, `triggered_by`, `session_key`,
  `run_key`, status, `output_file`, `completed_at`, `message`) is the
  ownership record for logs and private downloads. `TaskLog` rows carry the
  individual log lines.
- **Sessions.** DB-backed; `SESSION_COOKIE_AGE = USER_IDLE_TIMEOUT_SECONDS` (default 1800).
  `SessionIdleTimeoutMiddleware` logs the user out on real inactivity —
  polling URLs in `NON_ACTIVITY_PATHS` do not extend the clock — clearing the
  runtime registry, the region locks, and the selection.
- **Backend selection.** `db_backend.py` probes the Docker Engine and picks
  PostgreSQL (Compose master/replica) or SQLite; `DB_BACKEND` forces a choice.

### 5.6 Logging pipeline

- Task modules append plain strings to their `GLOBAL_LOGS` argument, which is
  the user's `UserLogList`. Each `append` persists a `TaskLog` row (on the
  DB-writer pool) and mirrors the line to
  `LOGS_DIR/user_logs/<username>.log` as `datetime [username] message`
  (`_write_user_log_file`, guarded by a module lock).
- `_user_logs(request)` returns the latest 20 lines filtered by
  `run__triggered_by=request.user` **and** `run__session_key`, each prefixed
  with `[username]` — the panel can never show another user's or common
  logs. `_split_log()` splits the trailing `---- <timestamp>`.
- Delivery: server-rendered into the `base_main.html` footer and refreshed by
  `dashboard.js` from the `logs` array of
  `GET /api/task/dashboard-data/`.
- Admin view: staff can read any user's mirror through
  `GET /api/admin/user-logs/` (see §5.8); the per-user panel itself still
  shows only the logged-in user's lines.

### 5.7 Frontend contracts

- **`dashboard.js`** — polls `/api/task/dashboard-data/` every 500 ms with the
  CR Planning date + regions; rewrites badges, running-task box, download
  links, and the log panel with signature-dedupe; opens the auth overlay
  (`auth-iframe`) when `password_required`/`otp_required`/notice/alert flags
  are set; `startTask()` POSTs `date`, `regions`, `region` to
  `/api/task/start/<id>/`.
- **`region_locks.js`** — `REGION_KEYS`, acquire/release/status endpoints,
  3000 ms heartbeat on every page. `applyLockMap()` disables another user's
  region and unchecks it only when it is not in the persisted selection;
  `region-locks:updated` events let Region CRs/NIAM re-render read-only
  rows. `window.RegionLocks` exposes `refreshStatus`, `acquire`, `release`,
  `managedRegions`, `syncPersistedSelection`, `getLocks`.
- **`home.html`** — region checkboxes render server-side with their persisted
  state; changes POST `/api/region-selection/` then re-fetch counts via
  `/filter-region-crs/`; the async restore delegates checkbox mutation to
  `RegionLocks.syncPersistedSelection()`.
- **`theme.js`** — `cr-theme` in localStorage, `data-theme` attribute on
  `<html>`, `prefers-color-scheme` default, and a `storage` listener keeping
  tabs in sync.
- **Region CRs / NIAM pages** — lock-aware row editability
  (`CAN_EDIT` + selection + `LOCKED_BY_OTHERS`), with the unassigned-row
  exception (rows missing region or circle stay editable for every logged-in
  user until both values are saved).

### 5.8 Operations dashboard (`/admin/`)

- **Routing.** `/admin/` is the custom staff operations dashboard
  (`views.admin_dashboard_view`), not Django's admin index. Django's model CRUD
  admin is mounted at `/admin/models/` by the root URLconf.
- **Access.** Staff only. A signed-in non-staff user is redirected to
  `/home/`; anonymous requests go through `login_required`.
- **Shell.** `base_main.html` exposes `body_class`, `top_nav`, and `footer`
  blocks. `admin_dashboard.html` overrides them to drop the Home/Dashboard/
  Contact-us links and the Running Task / Task Log Events footer. Every
  control on the page (anchors, date input, select, buttons) uses the shared
  theme tokens, and the Manage data button links to `/admin/models/`.
- **Snapshot.** `_admin_dashboard_snapshot(request)` builds the same payload
  server-side and for `GET /api/admin/dashboard-data/` (optional `date`):
  active night, CR counts, per-region/task health, locks, active runs, recent
  runs, users by role, and the user list for the log viewer. The page polls
  every 10 s and re-renders a section only when its JSON signature changes.
- **Model admin.** `/admin/models/` is Django's admin site, restyled to match
  through `templates/admin/base_site.html` and
  `dashboard/css/admin_theme.css`. The override maps Django's admin variables
  onto the app palette for light and dark, and bridges
  `localStorage["cr-theme"]` both ways so the admin and the app shell agree on
  the theme. `admin.site.site_header/site_title/index_title` are set in
  `dashboard/admin.py`.
- **User logs.** `GET /api/admin/user-logs/?username=&limit=` (staff only)
  reads the tail of `LOGS_DIR/user_logs/<sanitised username>.log`; when the
  file is gone it falls back to the matching `TaskLog` rows. The username is
  sanitised before building the path, so the endpoint cannot escape the log
  directory. The page's `users` snapshot merges active `UserManagement`
  accounts with any usernames that still have a log file.

### 5.9 Concurrency and isolation rules

| Rule                          | Enforcement                                                                                              |
| ----------------------------- | -------------------------------------------------------------------------------------------------------- |
| One process                   | `wsgi_app.py` forces `WSGI_WORKERS=1` (Gunicorn `gthread` / Waitress threads).                     |
| One run per (user, task)      | `RUN_REGISTRY.begin_if_idle()` atomic check-and-create.                                                |
| Private module state          | `load_fresh_module()` per run; name popped in `finally`.                                             |
| One ITSM session per account  | Per-account lock; tasks log in → work → log out sequentially in batches.                               |
| Shared workbooks              | `utils/file_locks.file_lock` (`fcntl` on Linux, `msvcrt` on Windows) around planning-sheet writes. |
| Region ownership              | DB `RegionLock` + TTL + heartbeat + server-side re-checks on start/save.                               |
| ORM inside Playwright threads | `_TASK_DB_WRITERS` thread pool (`_write_on_db_thread`).                                              |
| Simultaneous saves            | CoW models + `select_for_update` + unique active-row constraints.                                      |

### 5.10 Filesystem layout

```text
<DJANGO_DOWNLOAD_DIR>                       default ~/Automation/PS_Core_Automation/Task_Wise_Automation
├── {dd-b-yy}/                              per-night task outputs
│   ├── CR_Hygiene_Checks/{region}/CR_Hygiene_Checks_{region}.xlsx
│   ├── BPMS_CR_Hygiene_Checks/{region}/
│   │   ├── BPMS_CR_Hygiene_Checks_{region}.xlsx
│   │   └── Install_and_Backout_Plan_Files/…               manual technical designs
│   ├── MOP_Attachment_Approvals/{region}/MOP_Attachment_Approval_status_{region}.xlsx
│   ├── Plan_Files_Download/{region}/{CR}_{Circle}/Install Plans/…
│   ├── Plan_Files_Download/{region}/{CR}_{Circle}/Test Plans/…
│   ├── Plan_Files_Download/{region}/{CR}_{Circle}/Backout Plans/…
│   ├── Raw_Report_to_Template/{region}/…                  (task 1, fanned out)
│   ├── Planning_Sheet/{region}/Standard_Planning_Sheet.xlsx
│   ├── Final_Package_Preparation/Final_Package_<d-Mon-yyyy>.xlsx  (task 6, non-region)
│   └── NIAM_Excel_files/{region}/RITM {Input,Output}_PS_Core_<dd_%b_%Y>.xlsx
├── Users/<username>/{dd-b-yy}/<Task-Name>/                consolidated downloads
├── .task_status/<task>/<date>/<region>.json               shared status markers
├── logs/errors.log, logs/notice_timing.log               server logs
├── logs/user_logs/<username>.log                          per-user task logs
├── dead_row_cleanup_state.json               cleaner state file (atomic writes)
└── media/task_runs/<run_key>/…                            private per-run copies
```

### 5.11 Role access and navigation (`dashboard/access.py`)

- Roles form a linear hierarchy: Executor < Night-SPOC < Validator < Admin
  (Admin is a superset of all lower roles). Unknown/blank roles rank as
  Executor; `staff_only` entries additionally require `is_staff`;
  `is_superuser` does not bypass the hierarchy. The registry self-validates
  at import.
- One ordered `NAV_SECTIONS` registry drives the home hub, the sidebar and
  the server-side enforcement; adding/removing a page for a role is a
  one-row change.
- `@module_access(key)` gates page-render views (anonymous → login redirect,
  denied → 403 rendering `dashboard/403.html` with the user's own nav);
  `@module_access_json(key)` gates module-owned data APIs with a 403 JSON
  `{"error": "forbidden", "required_role": ...}`. Task-lifecycle,
  self-service and health endpoints stay ungated — run-ownership, self-check
  and lock logic guard them instead.
- Home hub: stacked scrollable sections with cards (no dropdowns). Sidebar:
  grouped by section, collapsible with `localStorage["cr-sidebar-collapsed"]`,
  responsive drawer on narrow viewports.
- New scaffold pages `/execution/` (CR Execution), `/itsm-tasks/` (ITSM
  Tasks), `/niam-ticket-status/` (NIAM Ticket Status); `/night-spoc/` was
  upgraded to the Night-SPOC Dashboard.
- Full contract: [`ROLE_ACCESS.md`](ROLE_ACCESS.md).

### 5.12 Team availability (`dashboard/Team/`)

- `TeamAvailability` (migration `0016_team_and_mail_models`): `user` FK,
  `date`, `status` (`Available`/`Absent`/`Buffer`/`Training`), `note`,
  `updated_by`, timestamps; unique `(user, date)`; index `(date, status)`.
- Entry page `/team/availability/` (date picker, per-member segmented status
  + note, All Available, Submit, live indicator) and analysis page
  `/team/availability/analysis/` (Today/1M/3M/6M/1Y buttons, KPI cards,
  per-member table + CSS bars), both Validator+.
- `POST /api/team/availability/bulk-update/` validates every row and performs
  a batch upsert via `bulk_create(update_conflicts=True)` inside one
  `default`-alias transaction, broadcasting only after commit (with a
  `client_nonce` echo). `GET /api/team/availability/analysis/?range=day|1m|3m|6m|1y`
  aggregates exact N-day inclusive windows (1/30/90/180/365 days).
  `/team/availability/?format=json` is the lightweight polling list.
- Realtime: `TeamAvailabilityConsumer` at `ws/team/availability/<YYYY-MM-DD>/`
  (Admin/Validator only, connect closed with 4403 otherwise), group
  `team_availability_<date>`. The client opens a WebSocket with backoff
  reconnect and falls back to 5-second polling; dirty (edited, unsaved)
  inputs are never overwritten by a remote broadcast.
- Full contract: [`TEAM_AVAILABILITY.md`](TEAM_AVAILABILITY.md).

### 5.13 Mail service (`dashboard/Mail/`, `outlook_bridge/`)

- Models (migration `0016_team_and_mail_models`): `MailJob` (action
  create/send/reply, to/cc/bcc, subject, body, `body_is_html`, reply fields,
  status `pending/processing/done/failed`, `retry_count`, `error`/`detail`,
  `created_by`, timestamps), `MailAttachment`, `MailInlineImage`,
  `MailRecipient` (domain/circle/noc scope + to/cc emails, casefolded
  normalized, unique scope, active flag, `updated_by`).
- Page `/mail/recipients/` (Mail ID Database CRUD plus the Outlook mail bridge check with client downloads), Validator+. The `/mail/` compose page was removed; the mail job APIs remain for backend integrations.
- Client bridge downloads: `/mail/client-bridge/downloads/` (JSON), `/mail/client-bridge/extension.zip` and `/mail/client-bridge/client.zip` (zips built on demand from `outlook_bridge/`).
- APIs: `/api/mail/jobs/` (GET own list, Admin sees all, `?status=`; POST
  multipart create with data-URI inline extraction), `payload/`
  (attachments hydrated to `data_b64`), `claim/` (atomic
  `pending → processing` CAS, 10-minute stale-lease reclaim, 409 if owned),
  `result/` (CAS `processing → done/failed` only; late results get 409 and
  never overwrite), attachment/inline-image downloads, and
  `/api/mail/recipients/` + `<pk>/` CRUD with validation.
- Queue lifecycle: the page dispatches **one job at a time**; a posted
  request that times out is never retried, so a double send is impossible.
- Client COM architecture (`outlook_bridge/`): extension content bridge +
  background service worker (`postMessage` protocol
  `outlook-native-bridge` / `outlook-native-bridge-result`),
  `native_host.py` Outlook COM logic, PowerShell install/uninstall, and a
  `local_helper/helper.py` fallback on `127.0.0.1:8765` used only when the
  bridge is unavailable. Attachments are hydrated to `data_b64` by the
  browser because the native host downloads URLs without cookies.
- Security: ownership checks on every endpoint, upload caps (25 MB/file,
  50 MB total, 20 attachments + inline images), magic-byte image validation
  (png/jpeg/gif/webp only), `nosniff` + CSP sandbox on inline images and the
  preview, email validation, and per-user WebSocket groups
  (`mail_jobs_user_<id>`) plus an admin group — no cross-user broadcasts.
- Full contract: [`MAIL_SERVICE.md`](MAIL_SERVICE.md).

### 5.14 Dead-row cleaner (`dashboard/utils/dead_row_cleanup.py`, `management/commands/cleanup_dead_rows.py`)

- `CoWModel` now carries `created_at`/`updated_at` (migration
  `0015_cow_timestamps`); every deactivation path stamps `updated_at`.
- Command flags: `--dry-run`, `--older-than-days` (default 7),
  `--batch-size` (default 500), `--keep-latest-inactive` /
  `--no-keep-latest-inactive` (default: keep the newest inactive version per
  `cr_no` for revert).
- Mechanics: keyset PK batches, per-batch atomic delete on the `default`
  alias, EXISTS-based keep-latest evaluated at delete time; works on SQLite
  and PostgreSQL; `parent_reference` is `SET_NULL`.
- Automatic 7-day cadence: a daemon thread started from
  `DashboardConfig.ready()` (guarded once per process, skipped in tests and
  management commands, runserver reload-aware) with a non-blocking
  interprocess file lock. State file:
  `LOGS_DIR/dead_row_cleanup_state.json` (atomic writes); a
  `MigrationRecorder` check skips the run until migration 0015 exists.
  Environment: `DEAD_ROW_CLEANUP_AUTOSTART` (default on),
  `DEAD_ROW_CLEANUP_CHECK_HOURS` (24), `DEAD_ROW_RETENTION_DAYS` (7).
- Production multi-worker deployments should run
  `python manage.py cleanup_dead_rows` from a scheduler with autostart off.

## 6. Cross-references

| Topic                                              | Document                                                |
| -------------------------------------------------- | ------------------------------------------------------- |
| Module/file map, exceptions, runtime flow          | [`PROJECT_DOCUMENTATION.md`](PROJECT_DOCUMENTATION.md) |
| Day-to-day workflows, locks, troubleshooting       | [`TEAM_HANDOVER.md`](TEAM_HANDOVER.md)                 |
| Endpoints, models, routing, backend internals      | [`TECHNICAL_BACKEND.md`](TECHNICAL_BACKEND.md)         |
| Theme tokens, motion, status highlighting, statics | [`FRONTEND_UI.md`](FRONTEND_UI.md)                     |
| Role hierarchy, module gating, navigation          | [`ROLE_ACCESS.md`](ROLE_ACCESS.md)                     |
| Team availability pages, APIs, realtime            | [`TEAM_AVAILABILITY.md`](TEAM_AVAILABILITY.md)         |
| Mail queue, Outlook bridge, recipient database     | [`MAIL_SERVICE.md`](MAIL_SERVICE.md)                   |
| Setup, configuration, deployment                   | [`../README.md`](../README.md)                         |
