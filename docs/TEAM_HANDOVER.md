# Team handover: running CR Process Automation

This document explains how to operate this repository. It is based only on files in the repository; it does not describe the VM or any external system state.

The app is a small internal automation dashboard. It shows CR work, starts browser automations, collects interactive login input, and exposes generated files for download. The framework is deliberately kept in the background here: what matters operationally is the task IDs, date convention, region locks, shared files, and login flow described below.

Related documentation: [`PROJECT_DOCUMENTATION.md`](PROJECT_DOCUMENTATION.md) for the full module/file/feature map, [`TECHNICAL_BACKEND.md`](TECHNICAL_BACKEND.md) for backend internals, [`FRONTEND_UI.md`](FRONTEND_UI.md) for the theme, motion, and favicon contract, [`ROLE_ACCESS.md`](ROLE_ACCESS.md) for role gating and navigation, and [`TEAM_AVAILABILITY.md`](TEAM_AVAILABILITY.md) / [`MAIL_SERVICE.md`](MAIL_SERVICE.md) for the team and mail features.

## 1. What is deployed

- Cross-platform WSGI launcher: `wsgi_app.py`
  - Linux / macOS / Linux VM / WSL2: Gunicorn with `gthread` workers (falls back to Waitress).
  - Windows: Waitress with threads.
  - Static files are served by WhiteNoise when installed, so nginx is optional.
- Launchers:
  - `start.sh` runs `python wsgi_app.py --migrate --collectstatic ...`.
  - `start.bat` runs `python wsgi_app.py --migrate --collectstatic ...`.
- **Keep one worker process.** Per-user run state and background task threads live in process memory (`WSGI_WORKERS=1`, the default). Multiple workers split that state and break status polling; `wsgi_app.py` now forces one worker even if `WSGI_WORKERS` is set higher.
- Playwright launches a **non-headless** Chromium. On a headless Linux host, `start.sh` wraps the server in `xvfb-run` when `DISPLAY` is unset. Install Xvfb with `sudo apt-get install xvfb`; use `NO_XVFB=1` to disable the wrapper.
- Browser binary path is resolved in `dashboard/__init__.py` from `cr_process_automation/pw-browsers/chromium-*`; missing folders raise `FileNotFoundError` at startup.
- The UI ships an explicit **Light/Dark** toggle in the header and on the login page. The choice is stored per browser in `localStorage["cr-theme"]`; with no saved choice the app follows the OS `prefers-color-scheme`. Motion is limited to state changes and is disabled under `prefers-reduced-motion: reduce`. Both the login and signed-in tabs use `dashboard/favicon.ico`. See [`FRONTEND_UI.md`](FRONTEND_UI.md).
- Important port mismatch: the README examples and nginx sample use port **8000**, but the current `wsgi_app.py` default is **9000**. Pass `--port` explicitly to avoid surprises.
- Database sessions are stored in the database and idle out after `USER_IDLE_TIMEOUT_SECONDS` (default `1800` seconds). Browser polling does not extend the idle timer. The selected-region list lives in the session, so logout/idle expiry clears it.
- Realtime features (team availability, mail queue status) use WebSockets via Channels. Run an ASGI server for instant updates: `python -m daphne -b 0.0.0.0 -p 9000 cr_process_automation.asgi:application`. Under plain WSGI every HTTP route still works and the pages fall back to polling. The channel layer is `InMemoryChannelLayer` unless `CHANNEL_REDIS_URL` is set.
- Deactivated copy-on-write rows are purged automatically after 7 days (`DEAD_ROW_RETENTION_DAYS`, checked every `DEAD_ROW_CLEANUP_CHECK_HOURS` = 24). In multi-worker production set `DEAD_ROW_CLEANUP_AUTOSTART=0` and run `python manage.py cleanup_dead_rows` from a scheduler instead (`--dry-run` first).
- Generated files and logs live under `DJANGO_DOWNLOAD_DIR` (`HOST_DOWNLOAD_FOLDER` is the same path). Logs are in `<download-root>/logs/errors.log` and `<download-root>/logs/notice_timing.log`; private media is under `<download-root>/media/`.

## 2. Main pages

All routes are registered in `dashboard/urls.py`; the menu labels come from `dashboard/views.py`.

| Route | Menu label | What an operator does there |
| --- | --- | --- |
| `/login/`, `/` | Login | Log in to the app. |
| `/home/` | Home | Role-based launcher showing the modules available to your role. |
| `/planning/` | CR Planning | Select a **night date** and one or more regions; run tasks 1–5, watch status/logs, and download shared artefacts. |
| `/contact-us/` | Contact Us | Team contact cards for Enjoy Maity and Karan Loomba (email + focus; no phone) with guidance for requests, access and night-shift issues. |
| `/night-execution/` | Night Execution | Select the **execution date**, fetch CRs assigned to the logged-in user, and start per-CR buttons: Automation Template, Activity HC, Activity CLI, CR Implementation Task, CR Closure. |
| `/night-spoc/` | Night-SPOC Dashboard | Planned CRs for the T+1 execution date (with an ITSM status fetch) and the NIAM tickets raised for that date. |
| `/region-crs/` | Region CRs | Fetch/save CR rows by **execution date** and region. Save permission is limited to Admin, Validator, and Night-SPOC roles, except rows missing region/circle, which any logged-in user can edit until both values are saved. Clicking a region tab selects that region and makes its rows editable. |
| `/cr_wise_status/` | CR-Wise Status | Fetch a status table by **execution date** (PAN-INDIA). |
| `/cr_history/` | CR History | Fetch by execution date or 1/3/6/12-month ranges (PAN-INDIA); supports download (without CoW `version`/`parent_reference_id` columns, with the same red-empty highlighting as the Final Email Package). Files are named `CR_History_<period>_<from>_to_<to>.xlsx` or `CR_History_<date>.xlsx` (`dd-Mon-yy`). Long values wrap in fixed-height rows with an in-cell scrollbar. Column headers sort (Execution Date ascending by default), fetched rows are cached for 5 minutes (Refresh bypasses), and a date and an interval clear each other instead of disabling the buttons. |
| `/niam-template-db/` | NIAM Template Database | Fetch CRs (task 8), view/edit NIAM rows, download the RITM Input template, and raise NIAM tickets (task 9). |
| `/niam-credentials/` | NIAM Credentials | Update your own NIAM OLM ID and password. |
| `/change-password/` | Change Password | Update your own application password (key icon in the header); the current password is verified and the session stays signed in. |
| `/execution/` | CR Execution | Scaffold page for executor CR execution tasks. |
| `/itsm-tasks/` | ITSM Tasks | Scaffold page for ITSM task tracking. |
| `/niam-ticket-status/` | NIAM Ticket Status | Scaffold page for raised NIAM ticket status. |
| `/team/availability/` | Team Availability | Mark each member Available/Absent/Buffer/Training for a day (Validator+); updates broadcast live to other open tabs. |
| `/team/availability/analysis/` | Team Availability Analysis | Availability KPIs and per-member trends for Today/1M/3M/6M/1Y. |
| `/team/calendar/` | Team Calendar (legacy) | 302 redirect to `/team/availability/` (same Validator+ gate); the calendar grid and holiday tools now live on Team Availability. |
| `/mail/recipients/` | Mail ID Database | Maintain To/Cc recipient mail ids per domain, circle and NOC; also checks the Outlook mail bridge (extension + background helper) and offers client downloads. |
| `/dashboard/` | — | Dashboard route also exists; the CR Planning page is `/planning/`. |
| `/admin/` | — | Staff-only operations dashboard: region board, task health, live runs/locks, recent runs, and a per-user task-log viewer. Non-staff are redirected to `/home/`. |
| `/admin/models/` | — | Django's model CRUD admin (users, tasks, runs, CR data). |
| `/health`, `/health/` | — | Unauthenticated liveness/readiness probe. |

Useful API routes:

- `/api/task/start/<task_id>/`, `/api/task/dashboard-data/`, `/download/task/<task_id>/`
- `/api/region-locks/acquire/`, `/api/region-locks/release/`, `/api/region-locks/status/`
- `/api/region-selection/` — GET reads, POST replaces the persisted selected-region list. Unchecking a region removes it immediately; losing or releasing its lock does not. The Region CRs region tabs write this same list.
- `/filter-region-crs/` — refreshes per-region CR counts from `MasterCRDatabase`, narrowed to the persisted selection.
- `/api/niam/fetch-crs/`, `/api/niam/generate-ticket/`, `/api/niam/save-changes/`
- `/api/user/update-niam-credentials/`
- `/api/team/availability/bulk-update/` (save a whole day), `/api/team/availability/analysis/?range=day|1m|3m|6m|1y`
- `/api/team/holidays/upload/` (import the holiday calendar xlsx/csv/pdf for an office)
- `/api/mail/jobs/` (list/create), `/api/mail/jobs/<pk>/claim/`, `/api/mail/jobs/<pk>/result/`, `/api/mail/jobs/<pk>/payload/`
- `/api/mail/recipients/` (Mail ID Database CRUD)
- WebSocket: `ws/team/availability/<YYYY-MM-DD>/` (Admin/Validator only)
- Login-support iframes: `/playwright-auth-iframe/`, `/playwright-password-iframe/`, `/playwright-notice-iframe/`, `/playwright-alert-iframe/`

## 3. Dates, nights, and access windows

This is the most common source of operator error.

- The UI date field displays `2-Nov-2026`. The browser input and every API payload still use `YYYY-MM-DD`; `date_display.js` only changes the visible label.
- **CR Planning and NIAM pages use the night date.** The selected night date `D` owns CRs that execute on `D + 1`.
  - `filter_region_crs()` adds one day before querying `MasterCRDatabase`.
  - `_validate_fetch_crs_date()` checks `D + 1` in `NIAMTicketGenerationTable`, `SelectedDateTable`, and `MasterCRDatabase`.
  - `_niam_period_query()` matches rows whose `sr_cr_start_date_time` date is `D + 1` (falling back to `execution_date` if the start time is null).
  - The NIAM page states the rule explicitly: to work on CRs executing `13-11-2026`, select `12-11-2026`.
- **Region CRs, CR-Wise Status, CR History, and Night Execution use the execution date directly**; they query `execution_date=<selected date>`.
- Access windows are not the same thing as the UI date:
  - NIAM access is documented in code as **22:00 on the night date → 08:00 the next day**. The NIAM fetch helper selects rows with `niam_access_start_date_time` on the selected date at hour `22`.
  - CR hygiene pre-checks use **21:00 on the selected date → 06:00 the next day**.
  - Fixture data commonly shows CR maintenance windows such as `00:00:00 - 06:00:00`, and sometimes `23:00:00 - 06:00:00`. Use the data already in `MasterCRDatabase`; do not rewrite the date/window logic when an operator sees a different window.
- Folder labels are task-owned:
  - Tasks 1–5 use `%d-%b-%y` (for example `12-Nov-26`).
  - Tasks 7–9 use `%d_%b_%Y` (for example `12_Nov_2026`).
  - NIAM workbook filenames use the `%d_%b_%Y` label: `RITM Input_PS_Core_<night>.xlsx` and `RITM Output_PS_Core_<night>.xlsx`.

If Fetch CRs says "No Data" but CRs exist on the picked date, select the previous date as the night date. The backend includes this hint in its error message.

## 4. Task catalogue (IDs 1–9)

Defined in `dashboard/views.py`.

| ID | Exact name | Where started | Auth group | Artefact behaviour |
| --- | --- | --- | --- | --- |
| 1 | RAW Report to Template | CR Planning | ITSM (`TASKS_REQUIRING_AUTH`) | Shared raw report and planning sheet per night/region. |
| 2 | CR Hygiene Checks | CR Planning | ITSM | One file per selected region: `{date}/CR_Hygiene_Checks/{region}/CR_Hygiene_Checks_{region}.xlsx` (sheet `Non_BPMS_CR_Hygiene_Checks`), containing only that region's CRs. Download consolidates to `Users/<user>/{date}/CR Hygiene Checks/CR_Hygiene_Checks_<regions joined with 'and'>.xlsx` with formatting preserved. |
| 3 | Install/Test Plan Downloads | CR Planning | ITSM | Plan files per CR under `{date}/Plan_Files_Download/{region}/{CR}_{Circle}/Install Plans|Test Plans|Backout Plans`, each CR only in its own region folder. Download zips the selected regions' CR folders to `Users/<user>/{date}/Install_Test_Plan_Downloads/Plan_Files_Download_<regions and>.zip`. |
| 4 | BPMS CR Hygiene Checks | CR Planning | ITSM | One file per selected region: `{date}/BPMS_CR_Hygiene_Checks/{region}/BPMS_CR_Hygiene_Checks_{region}.xlsx` (sheet `BPMS_CR_Hygiene_Checks`). Download consolidates to `Users/<user>/{date}/BPMS CR Hygiene Checks/BPMS_CR_Hygiene_Checks_<regions and>.xlsx` with formatting preserved. |
| 5 | MOP Attachment & Approvals | CR Planning | ITSM | One file per selected region: `{date}/MOP_Attachment_Approvals/{region}/MOP_Attachment_Approval_status_{region}.xlsx`. Download consolidates to `Users/<user>/{date}/MOP_Attachment_Approvals/MOP_Attachment_Approval_status_<regions and>.xlsx`. |
| 6 | Final Email Package | CR Planning | — | Exports the night's **planned** `SelectedDateTable` rows with only the planning-sheet template columns (no `version`/`is_active`/other CoW metadata) to `{date}/Final_Package_Preparation/Final_Package_<d-Mon-yyyy>.xlsx`, styled with a blue header and red cells for blank/NA values in the restricted columns. Download serves the private run copy. |
| 7 | NIAM Ticket Generation | NIAM Template Database | NIAM | Strict-eligibility generation flow; uses `dashboard.task_modules.niam_ticket_generation.tasks`. |
| 8 | Fetch CRs | NIAM Template Database "Fetch CR" | NIAM | No download of its own. Validates the night, rebuilds `SelectedDateTable` for `D + 1`, and adds NIAM template rows for `NIAM Ticket Required = Yes`; every row whose CR is not marked Yes and has no raised ticket is pruned, and the RITM Input workbook is written to every selected region. |
| 9 | Raise NIAM Tickets | NIAM Template Database "NIAM Ticket Generator" | NIAM | Updates `NIAMTicketGenerationTable` with RITM number / `Failure Reason` and writes `RITM Output_PS_Core_<night>.xlsx`. |

`TASKS_REQUIRING_AUTH = {1, 2, 3, 4, 5}`. Tasks 7–9 are NIAM work and are intentionally absent from the CR Planning task table. Task 8 has `download_required: False`; tasks 1–7 and 9 have downloads enabled.

## 5. Day-to-day workflows

### CR Planning (tasks 1–5)

1. Open `/planning/` (from the Home launcher or the sidebar).
2. Select the night date and at least one region. The exact checked set is saved to the Django session; it stays selected across page navigation and reloads until you uncheck it or the session ends.
3. Selecting a region also acquires a DB-backed lock; other users see it disabled with the holder's name. A lock held by someone else never silently clears your saved selection. The `/filter-region-crs/` call refreshes all/planned CR counts for the selected regions.
4. Start tasks in sequence. A task runs in a background thread with an isolated runtime, logs, and `TaskRun` owned by the current user/session.
5. Watch the status cell and log panel; `dashboard.js` polls the dashboard API every 500 ms and includes `run_key` in every auth iframe URL. Statuses include `Running`, `Completed`, `Failed`, `Waiting for Password`, `Waiting for OTP`, and `Waiting for Sign-in Approval`. A second start is rejected while the same user/task is still active.
6. Download becomes available when the expected artefact exists for **all** selected regions, independent of the badge status. Older private `MEDIA_ROOT/task_runs/<run_key>/` copies remain owner/session scoped.

### NIAM Template Database

1. Open `/niam-template-db/` and select the **night** date (or a range shortcut).
2. Click **Fetch CR** (task 8). The backend refuses dates without CRs for `D + 1` and tells you if you picked the execution date by mistake.
3. Edit allowed NIAM columns where permitted, then **Save Changes**. Only rows whose derived region is in the persisted selection are editable. Blank values are allowed for placeholders; list columns must use allowed options. Saves write to both `NIAMTicketGenerationTable` and the derived regional workbook.
4. Click **Download Template** for `RITM Input_PS_Core_<night>.xlsx`.
5. Click **NIAM Ticket Generator** (task 9). When it finishes, the page offers the `RITM Output` workbook download.
6. If Microsoft sign-in needs attention, use the iframe prompt described in section 7. Do not restart the task while the prompt is open.

### Team availability

1. Open `/team/availability/` and pick the day (at most 1 day ahead).
2. Set each member's status (Available/Absent/Buffer/Training) and an optional note; **All Available** resets everyone to Available.
3. **Submit** saves the whole day in one transaction. Other open tabs update instantly when WebSockets are available (daphne running), otherwise within ~5 s by polling.
4. An input you edited but have not submitted is never overwritten by someone else's save.
5. `/team/availability/analysis/` shows KPI cards and per-member trends for Today/1M/3M/6M/1Y (exact windows of 1/30/90/180/365 days).

### Mail

1. `/mail/recipients/` maintains the recipient directory (domain/circle/noc scope, To/Cc lists, active flag) and hosts the **Outlook mail bridge check**: it reports whether the browser extension is installed and the background helper (`127.0.0.1:8765`) is running, with one-click downloads for the extension and the full client package.
2. Mail jobs are created and driven through the **mail APIs** (backend integrations, no UI page): a worker claims a job (`pending` -> `processing`), the Outlook bridge on the client sends it, then reports the result (`done`/`failed`).
3. A timed-out send is never retried (no double send); a job whose worker died is reclaimable after the 10-minute lease, and a late result is refused with 409.
4. If the bridge is not installed/running the job stays `pending` - install per [`outlook_bridge/README.md`](../outlook_bridge/README.md), or run the local helper fallback on `127.0.0.1:8765`.

### Night Execution, Region CRs, CR History, CR-Wise Status

- These pages use the **execution date** directly.
- Night Execution filters active `MasterCRDatabase` rows by `activity_executor` matching the logged-in user's employee name, username, or full name **and** by the persisted region selection. Statuses/task buttons reject CRs outside that selection.
- CR-Wise Status and CR History are read-only but also filter rows server-side to the persisted selection, including exports.
- Region CRs and NIAM Template Database share the same edit-role check (`Admin`, `Validator`, `Night-SPOC`) and additionally mark unselected-region rows read-only. Exception: Region CRs rows missing region or circle are editable by any logged-in user until both values are saved.
- On Region CRs, the region tabs drive editability: clicking **North/West/East/South** acquires that region's lock, writes the same persisted session selection as CR Planning, and turns its rows into editable controls. A tab whose region is locked by another user stays muted/read-only and shows the holder. Unselected regions stay muted and read-only. The Save button is enabled when at least one loaded row is editable — a selected unlocked region or a row missing region/circle.
- Region CR saves can rebuild `SelectedDateTable` for affected execution dates and renumber NIAM rows.

## 6. Region locks and shared artefacts

### One login per user

- Each device gets a long-lived `cr_device_id` cookie; together with the browser User-Agent it forms a device fingerprint.
- Only one session per user is active at a time (`UserDeviceSession`). Signing in on another device or browser closes the earlier session immediately (its stored session, region locks and in-memory runs are released), and the earlier device is returned to the login page on its next request.
- Logging out (or the idle timeout) clears the active record. A session created before this feature is kept until it ends normally.
- If a device blocks cookies, its fingerprint cannot be remembered, but the single-session rule still holds because it is enforced on the session key.

### Locks

- Region keys: `north`, `west`, `east`, `south`.
- Lock records are in the `RegionLock` table on the default database.
- TTL is `REGION_LOCK_TTL_SECONDS = 120`.
- `region_locks.js` polls status every `3000` ms and renews the selected regions on each heartbeat on **every logged-in page** (it is loaded from `base_main.html`). Locks are released only by an explicit uncheck, logout, or idle timeout — navigating to another page no longer releases them, so another user can no longer grab a region in the gap (the old unload release caused the selected-region checkboxes to flicker for simultaneous users). Expired rows are purged lazily; heartbeats are real activity and keep the session alive.
- Another user's region checkbox is disabled and shows the holder's full name or username. If the region is still in your saved selection it remains checked, so losing a lock does not silently clear the selection.
- Region CRs and NIAM use the same heartbeat: a selected region whose lock is held by another user renders read-only there too. Clicking a locked Region CRs tab is refused until the holder releases it or the TTL expires.
- `start_task()` rechecks conflicts and rejects the start with title `Region Locked` if any selected region is held by someone else.
- Acquire is transactional (`select_for_update` plus an `IntegrityError` retry) so simultaneous selections of the same region cannot both win.

### Shared artefact paths

Root pattern for tasks 2–5 (each task owns a folder; one file per selected
region, only that region's CRs inside):

```text
settings.HOST_DOWNLOAD_FOLDER/{date}/<Task-Folder>/{region}/...
```

Central templates are set in `dashboard/__init__.py`:

```text
<root>/{date}/Raw_Report_to_Template/{region}/
<root>/{date}/Planning_Sheet/{region}/
<root>/{date}/CR_Hygiene_Checks/{region}/CR_Hygiene_Checks_{region}.xlsx
<root>/{date}/Plan_Files_Download/{region}/{CR}_{Circle}/Install Plans/...
<root>/{date}/Plan_Files_Download/{region}/{CR}_{Circle}/Test Plans/...
<root>/{date}/Plan_Files_Download/{region}/{CR}_{Circle}/Backout Plans/...
<root>/{date}/BPMS_CR_Hygiene_Checks/{region}/BPMS_CR_Hygiene_Checks_{region}.xlsx
<root>/{date}/MOP_Attachment_Approvals/{region}/MOP_Attachment_Approval_status_{region}.xlsx
<root>/<night>/NIAM_Excel_files/<region>/... (see below)
```

No region folders are created directly under the date folder. `BPMS_CR_HYGIENE_CHECKS_FILE`
is the variable name for the `BPMS_CR_Hygiene_Checks_{region}.xlsx` path; the
BPMS task's `Install_and_Backout_Plan_Files` folder sits inside the same region
folder.

Per-user consolidated downloads (built fresh on every Download click by
`dashboard/utils/consolidated_downloads.py`):

```text
<root>/Users/<username>/{date}/CR Hygiene Checks/CR_Hygiene_Checks_<regions and>.xlsx
<root>/Users/<username>/{date}/Install_Test_Plan_Downloads/Plan_Files_Download_<regions and>.zip
<root>/Users/<username>/{date}/BPMS CR Hygiene Checks/BPMS_CR_Hygiene_Checks_<regions and>.xlsx
<root>/Users/<username>/{date}/MOP_Attachment_Approvals/MOP_Attachment_Approval_status_<regions and>.xlsx
```

`<regions and>` joins the selected region names with `and` (underscored), e.g.
`north_and_west`. The merged status workbooks keep the header styling and
per-cell formatting (fills, alignment, borders, column widths) of the
per-region files. Tasks 1 and 9 still write one artefact that
`publish_region_output()` fans out to every selected region folder.

NIAM workbooks:

```text
<root>/<night>/NIAM_Excel_files/<region>/RITM Input_PS_Core_<night>.xlsx
<root>/<night>/NIAM_Excel_files/<region>/RITM Output_PS_Core_<night>.xlsx
```

`REGION_TASK_IDS = (1, 2, 3, 4, 5, 9)`. Tasks 2–5 write one artefact per selected region themselves; only tasks 1 and 9 fan their artefact out to every selected region folder. The Download endpoint builds the per-user consolidated file/zip from the per-region outputs when all selected regions are ready; shared outputs may be downloaded by any logged-in user once all selected regions have the file, and private/legacy run copies still require ownership. Path traversal outside allowed roots is rejected.

`raw_report_file` and `planning_sheet` remain guarded by the task modules' own file locks.

### Shared status markers and AND logic

Markers are kept outside artefact folders:

```text
<root>/.task_status/<task_id>/<date-label>/<region>.json
```

Each file contains `{"status":"..."}`. The CR Planning badge reduces the selected regions as follows:

- `Failed` if **any** selected region marker is `Failed`.
- `Completed` only if **every** selected region marker is `Completed`.
- If no markers exist but the expected artefact exists for every selected region, the badge is `Completed` (legacy compatibility).
- Otherwise `Pending`. A `Running` marker therefore still displays as `Pending` until all selected regions finish.

No schema change was needed for this: status is stored in marker files under the download root, not in database tables. The existing `region` columns on `MasterCRDatabase` and `SelectedDateTable` are used only for CR data.

## 7. NIAM credentials, MFA, and iframe alerts

### Credentials

- Page: `/niam-credentials/`; endpoint: `/api/user/update-niam-credentials/` (POST JSON).
- Fields: `niam_olm_id`, `niam_password`, `confirm_niam_password`.
- Any logged-in user can update only their own credentials. Password minimum: 8 characters with at least one letter and one digit.
- The page shows the saved OLM ID and whether a password is set; it does not display the stored password.
- Credentials are stored against the Django username and used by the NIAM Playwright flow.

### Login and MFA behaviour

- Each NIAM ticket run writes a private browser storage file at `MEDIA_ROOT/niam_sessions/niam_session_<run_key>.json`, so concurrent users do not overwrite cookies.
- The login helper handles Microsoft's `Choose a way to sign in` chooser: it looks for a visible `Use my password` or `Approve a request` option rather than a hidden DOM template.
- After a password it detects visible `Approve sign in`, `Verify your identity`, or `Face, fingerprint, PIN, or security key` prompts. On the verification path it can click `Approve a request on my Microsoft Authenticator app`.
- The Microsoft Authenticator sign-in code is displayed in a **read-only notice iframe** with status `Waiting for Sign-in Approval`; it is cleared once the sign-in prompt disappears.
- Wrong OLM ID / password produces a blocking alert in the alert iframe, with messages pointing to `NIAM Credentials`. Alerts stay until acknowledged or replaced by a new run; the frontend remembers them by `task.id`, `run_key`, and `alert_seq` so the 3-second poll does not reopen them.
- `Waiting for Password` and `Waiting for OTP` states open the corresponding interactive iframe. Interactive prompts and the time-sensitive notice take priority over alerts.
- Timing checkpoints are logged by `dashboard.notice` to `<download-root>/logs/notice_timing.log`; errors go to `<download-root>/logs/errors.log`.

Live tail on Linux (from the repository root):

```bash
chmod +x scripts/watch_niam_timing.sh
./scripts/watch_niam_timing.sh                 # timing + errors + journal
./scripts/watch_niam_timing.sh --no-journal    # files only
./scripts/watch_niam_timing.sh --reset         # clear timing log first
SERVICE=cr-app ./scripts/watch_niam_timing.sh  # choose the systemd unit
```

The script also writes a timestamped capture under `cr_process_automation/logs/`.

## 8. Local setup and run

From the repository root:

```bash
python -m venv .venv
. .venv/bin/activate                 # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python setup_browsers.py

# Linux/macOS/VM
./start.sh                           # or: ./start.sh --host 127.0.0.1 --port 8000

# Windows
start.bat                            # or: start.bat --host 127.0.0.1 --port 8000
```

`start.sh` / `start.bat` already run migrations and `collectstatic`.

Database bootstrap uses auto selection by default:

```bash
cd cr_process_automation
python db_start.py              # Docker Engine reachable -> PostgreSQL, otherwise SQLite
python db_start.py --db sqlite  # force SQLite; Docker is never contacted
python db_start.py --db postgresql  # require Docker/Dockerized PostgreSQL
```

`DB_BACKEND` (or `DJANGO_DB_BACKEND`) accepts `auto`, `sqlite`, and `postgresql`.
`auto` probes the Docker daemon with `docker info`; `docker compose version` alone
is not treated as a running Engine. Set `DB_BACKEND=postgresql` explicitly for
production hosts that must never fall back to SQLite.

When you want migrations but want to **keep the existing database contents**, run:

```bash
cd cr_process_automation
python db_start.py --no-sync
```

`db_start.py` also skips the `sync_data.json` load automatically when the target database already contains application rows, because a full snapshot fixture can collide with the copy-on-write unique constraints (for example `master_cr_database.cr_no`). Use `--no-sync` to skip it explicitly, or `--force-sync` to attempt the load anyway. In PostgreSQL mode it still starts/recreates containers, waits for master health and replica streaming, and runs migrations on the master; the replay-position check for the fixture load is skipped when the load is skipped. In SQLite mode it runs migrations against `db.master.sqlite3` and never touches Docker. `--fresh` destroys PostgreSQL volumes or SQLite files and must not be used for routine restarts; `--status` reports the active backend. `db_start.py` normalizes shell-script line endings only before starting PostgreSQL containers.

`db_stop.py` uses the same selection: it writes `sync_data.json` for either
backend, creates a `.sqlite3` backup for SQLite or a `.sql` dump for PostgreSQL,
and skips all Compose commands in SQLite mode.

For an external PostgreSQL instance, set `DB_BACKEND=postgresql`, point the
`DB_*` settings at it, and run:

```bash
python manage.py migrate
python manage.py loaddata cr_process_automation/sync_data.json
```

Configuration is read from the process environment or `cr_process_automation/dashboard/.env`. Production should set `DJANGO_DEBUG=False`, a unique `DJANGO_SECRET_KEY`, restricted `DJANGO_ALLOWED_HOSTS`, `DJANGO_CSRF_TRUSTED_ORIGINS`, and, behind TLS, `DJANGO_BEHIND_PROXY=True` and `DJANGO_SECURE_COOKIES=True`. Do not commit credentials, tokens, or keys.

## 9. Deployment and operations facts

- `deploy/nginx.conf` is a sample reverse proxy: app on `127.0.0.1:8000`, keepalive upstream, and optional static-file alias and TLS blocks. Replace hostnames, alias paths, and certificates for your site.
- Behind nginx on the same machine: `./start.sh --host 127.0.0.1 --port 8000` or `start.bat --host 127.0.0.1 --port 8000`.
- In a Linux VM on a Windows host, either bind to `0.0.0.0`/the bridged IP and open firewalls, or forward a host port (example: host `8080` → guest `8000`), or run nginx on the Windows host with `upstream cr_app { server <guest-ip>:8000; }`.
- Restart the WSGI server after deploying code. Waitress/Gunicorn do not auto-reload; database sessions survive a restart, in-memory task state does not.
- `deploy.py` is a thin wrapper that puts `cr_process_automation/` on `sys.path` and forwards arguments to Django management commands.
- `README.Docker.md` mentions `docker compose up --build` with the app at `http://localhost:9000`; the primary operational path in `README.md` is the WSGI launcher.
- Use `python wsgi_app.py --help` to see launcher options (`WSGI_HOST`, `WSGI_PORT`, `WSGI_WORKERS`, `WSGI_THREADS`, `WSGI_SERVER`, timeout).
- For instant team-availability/mail updates, run an ASGI server (instead of or alongside WSGI): `python -m daphne -b 0.0.0.0 -p 9000 cr_process_automation.asgi:application`. WSGI alone serves every HTTP route; realtime pages then poll instead of pushing.
- Dead-row cleanup runs itself from the app process every `DEAD_ROW_CLEANUP_CHECK_HOURS` (default 24). In multi-worker production set `DEAD_ROW_CLEANUP_AUTOSTART=0` and schedule `python manage.py cleanup_dead_rows` — try `--dry-run` first; tune `--older-than-days`/`--batch-size`, and keep the default keep-latest rule so the newest inactive row per CR stays revertable.

## 10. Troubleshooting

| Symptom | Check |
| --- | --- |
| Region checkbox disabled with another user's name | The holder owns the lock. Wait for the 120 s TTL to expire or ask the holder to uncheck/close the page/log out. Your saved selection is not cleared by this. |
| Save Changes disabled / rows read-only | The row's region is not in your persisted selection, or another user holds its region lock. Select/click the region on CR Planning or Region CRs; a locked tab shows the holder and stays read-only until released. Rows missing region or circle are the exception: any logged-in user can edit them until both values are saved. An empty selection means no assigned region is editable. |
| Task start fails with `Region Locked` | A selected region was acquired by someone else between selection and start. Refresh and reselect. |
| Task start fails with `Region Not Selected` although the checkboxes are checked | The session's saved selection lagged behind the checkboxes. Selection writes are serialized and the Start button now waits for a pending write, so this should not recur; if it does, uncheck and re-check the named regions once to re-save the selection. |
| Status stays `Pending` but files exist | The selected regions must all have the expected artefact. Check the per-region folder and `.task_status/<task>/<date>/<region>.json`. A `Running` marker reduces to `Pending`. |
| Download button hidden | Download requires the artefact in **every** selected region folder, not just one. Verify the task-owned date label (`%d-%b-%y` vs `%d_%b_%Y`). |
| Task 6 produces no file | The selected night must have **planned** `SelectedDateTable` rows for the following execution date. An empty result is reported as Completed with no download. |
| `No Data` from Fetch CRs | The date is probably the execution date. Select the previous night date. The backend error may suggest the exact date. |
| NIAM template shows no rows for a selected night | The page matches `D + 1` on `sr_cr_start_date_time` (or `execution_date` when the start is null). Confirm the CRs execute on the following day. |
| NIAM sign-in alert iframe appears | Check the saved OLM ID/password in NIAM Credentials, acknowledge the alert, and retry. Wrong ID and wrong password have distinct log messages. |
| Sign-in code iframe is open | This is normal during Authenticator approval. Match the code on the phone, approve, and wait for the notice to clear. |
| Password/OTP iframe does not respond | The runtime is process-local and each submission must carry the current `run_key`. Confirm a single WSGI worker, hard-refresh the page so the iframe has the new `run_key`, keep the tab on the same app process, and check `errors.log` for `Stale Run` / `Stale OTP` / `Stale Password`. |
| Task 2 fails with `Locator.fill: Timeout` on `arid_WIN_3_1000000182` | The BMC Remedy search box stayed read-only. Only one context may use an ITSM account at a time: task 2 runs its batches sequentially and `itsm_account_lock()` blocks a second run for the same account. Check the log for `ITSM session lock acquired` and `ITSM batch N/M failed`. |
| Task 2 fails with `zipfile.BadZipFile: File is not a zip file` | A run that crashed while writing the per-region status workbook left a zero-byte or invalid `.xlsx`. The next run now moves it aside as `<file>.corrupt-<timestamp>` and writes a fresh workbook. Find the backups next to the status file; delete them when no longer needed. |
| Task 2 fails with `AttributeError: 'NoneType'` / `ExcelModifier has no worksheet` | The per-region planning sheet was missing. Task 1 now copies its finished planning sheet into every selected region folder. If an older run left only the primary region, task 2 reuses the first readable copy and logs the fallback; if none exists it still writes the status file and skips the planning-sheet cell updates. Re-run task 1 for the night to republish the sheet. |
| Browser task fails on headless Linux | Install Xvfb or provide a `DISPLAY`; verify the Chromium folder under `pw-browsers` and run `python setup_browsers.py`. |
| Stale UI after deployment | Restart the WSGI server and hard-refresh the browser to bypass cached static files. |
| DB startup fails on Windows line endings | In PostgreSQL mode, `db_start.py` normalizes `.sh` files; container scripts are forced to LF, host scripts to CRLF on Windows. |
| Auto mode unexpectedly uses SQLite | Docker CLI may be installed while the Engine is stopped. Run `docker info`; start Docker or set `DB_BACKEND=postgresql` explicitly. |
| Replica appears behind | Check `python db_start.py --status` and `docker compose logs db-replica`. A plain `db_start.py` waits for replay; `--no-sync` deliberately skips that load-specific wait. SQLite mode has no replica to compare. |
| Polling appears to keep sessions alive | It does not. Idle timeout is based on real activity; users will be logged out after `USER_IDLE_TIMEOUT_SECONDS`. |
| Signed out unexpectedly on one device | Another login for the same account replaced this session (one device per user). Sign in again; the newest login always wins. |
| Login works but the device is not remembered | The browser blocks the `cr_device_id` cookie. Single-session enforcement still works; only the device label/fingerprint cannot be persisted. |
| Task fails with `no such column: ...created_at` (or another missing column) | The runtime database is behind the code. Run `python manage.py migrate` (both default and replica are migrated by `start.sh`/`start.bat` or `wsgi_app.py --migrate`) and restart the server. |
| Playwright task fails with `NotImplementedError` in `asyncio.create_subprocess_exec` | Running under daphne/ASGI on Windows: importing daphne switches the asyncio policy to the Selector loop, which cannot spawn subprocesses. Task threads now reset the policy to the Proactor loop automatically (`dashboard/utils/event_loop.py`); make sure the server was restarted after this fix.
| Team availability not updating live | WebSockets need an ASGI server (daphne). Under WSGI alone the page polls every ~5 s — updates are delayed, not lost. |
| Availability submit rejected | Status must be one of Available/Absent/Buffer/Training, the date `YYYY-MM-DD`, and at most 1 day ahead. |
| Mail job stuck in `pending` | The Outlook bridge is not installed/running on the composer's machine. Check the bridge status card on `/mail/recipients/` and `outlook_bridge/README.md`. |
| Mail job stuck in `processing` | The bridge died after claiming; the 10-minute stale lease lets the next dispatch reclaim it. A late result is refused (409) — the mail is never double-sent. |
| Attachment rejected at compose | Caps are 25 MB per file, 50 MB per job, max 20 attachments + inline images; inline images must be png/jpeg/gif/webp (magic-byte checked). |

## 11. Recent region-based changes

Current committed HEAD is `5564b1d Fix concurrent ITSM authentication`. Relevant recent history:

- `a5485c2` — user-scoped sessions and NIAM file isolation.
- `d49a4c6` — NIAM login timing diagnostics and robust MFA handling.
- `62216d6` — handle `Approve a request` on the Microsoft sign-in chooser.
- `2c33eb9` — region-based task outputs and backend CR refresh.
- `6ba8c55` — shared task outputs downloadable by any logged-in user.
- `1bbf8e7` — remove the `MasterCRDatabase` detail table from the CR Planning UI.
- `cefe5dc` — shared per-region status markers with boolean AND reduction.

These changes reused existing `region` columns and did not require a schema migration.

## 12. Source files used

- `README.md`, `README.Docker.md`, `start.sh`, `start.bat`, `wsgi_app.py`, `deploy.py`, `deploy/nginx.conf`
- `cr_process_automation/db_start.py`, `cr_process_automation/cr_process_automation/settings.py`, `cr_process_automation/cr_process_automation/urls.py`
- `cr_process_automation/dashboard/views.py`, `urls.py`, `models.py`, `services.py`, `__init__.py`
- `cr_process_automation/dashboard/utils/region_paths.py`, `region_status.py`, `niam_paths.py`, `task_runtime.py`
- `cr_process_automation/dashboard/Region_CRs/views.py`, `Night_Execution/views.py`, `Night_Execution/services.py`, `CR_Wise_Status/views.py`
- `cr_process_automation/dashboard/task_modules/` (NIAM, ITSM tasks, `dependencies/playwright_common_methods_.py`, `dependencies/extra_dependencies.py`)
- `cr_process_automation/dashboard/templates/dashboard/` and `static/dashboard/js/` (`home.html`, `niam_template_db.html`, `niam_credentials.html`, `region_crs.html`, `cr_history.html`, `cr_wise_status.html`, `night_execution.html`, `night_spoc.html`, `dashboard.js`, `region_locks.js`)
- `scripts/watch_niam_timing.sh` and local `git log --oneline`
