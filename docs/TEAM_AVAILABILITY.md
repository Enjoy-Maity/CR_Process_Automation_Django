# Team Availability

Scope: daily team availability tracking (Team Management section,
Validator+). Code lives in `cr_process_automation/dashboard/Team/` with
templates `dashboard/templates/dashboard/team_availability*.html`. See
[`ROLE_ACCESS.md`](ROLE_ACCESS.md) for gating and
[`TECHNICAL_BACKEND.md`](TECHNICAL_BACKEND.md) for the shared runtime model.

## 1. Model

`TeamAvailability` (migration `0016_team_and_mail_models`):

| Field | Notes |
| --- | --- |
| `user` | FK to `UserManagement` (team members are existing active accounts). |
| `date` | Availability date. |
| `status` | `Available` / `Absent` / `Buffer` / `Training`. |
| `note` | Optional free text. |
| `updated_by` | FK to the user who last saved the row. |
| timestamps | `created_at` / `updated_at`. |

Constraints: **unique `(user, date)`**; index on `(date, status)`.

## 2. Pages

![Team Availability page](images/team-availability.png)

![Team Availability Analysis page](images/team-availability-analysis.png)

- **`/team/availability/`** (entry): date picker (bounded: at most 1 day in
  the future, 5 years back), one row per active member with a segmented
  status control (Available/Absent/Buffer/Training) and a note field,
  **All Available** bulk button, **Submit**, a live connection indicator and
  toast on updates.
- **`/team/availability/analysis/`**: **Today / 1M / 3M / 6M / 1Y** range
  buttons (reusing the region-tab-btn style) above **centred day-type tabs**
  — **Team Availability** (default) / **Holidays** / **Weekends**; the active
  tab is highlighted and each one requests
  `?day_type=working|holiday|weekend`. KPI cards and a per-member table
  whose columns are rebuilt per tab (JS is inline in
  `team_availability_analysis.html`):
  - *Team Availability*: Member, Role, Available, Buffer, Training,
    **Total Availability** (= Available + Buffer + Training), Absent,
    **Availability %**, **Holidays**, **Weekends**, Distribution.
  - *Holidays / Weekends*: same table without the Absent column (its legend
    entry is hidden too).
  - **Availability %** is computed against the days of the tab's category
    in the range (working days for the Team Availability tab, holidays for
    Holidays, weekends for Weekends); the **Holidays / Weekends** columns
    on the Team Availability tab show Available + Buffer + Training
    recorded on holiday / weekend dates inside the interval.
  - If the API answers with HTML instead of JSON (expired session or an
    unexpected response) the page shows a friendly message
    ("Your session may have expired — reload the page and sign in again")
    instead of a JSON parse error.

Both pages are gated `@access.module_access("team_availability")` /
`"team_availability_analysis"` (Validator and above).

## 3. APIs

| Endpoint | Contract |
| --- | --- |
| `POST /api/team/availability/bulk-update/` | Body: `date` + per-member `{user_id, status, note}` rows. Validates every row, then performs a **batch upsert** via `bulk_create(update_conflicts=True)` inside one `transaction.atomic(using="default")`; sets `updated_by`. Broadcasts the change **after the transaction commits**, so a rolled-back write is never announced. Echoes a `client_nonce` so the originating tab can ignore its own echo. |
| `GET /api/team/availability/analysis/?range=day\|1m\|3m\|6m\|1y[&date=][&day_type=working\|holiday\|weekend]` | Aggregates over an **exact N-day inclusive window** ending at the selected date (`ANALYSIS_RANGE_DAYS`: day=1, 1m=30, 3m=90, 6m=180, 1y=365; `date` defaults to today, invalid → 400). `day_type` (default `working`, invalid values → 400) picks one exclusive day category: **weekend first, then holiday, else working**; holiday/weekend records never leak into working-day figures. Returns KPI/per-member counts for that category plus `day_counts` (dates per category), `day_type`, and per-member `total_availability` (= Available + Buffer + Training), `holiday_available` / `weekend_available` (Available + Buffer + Training recorded on holiday / weekend dates) and `availability_pct` (= `total_availability / day_counts[day_type] * 100`). |
| `GET /team/availability/?format=json&date=YYYY-MM-DD` | Lightweight per-date list (`{date, entries: [{user_id, status, note}]}`) used by the **polling fallback**; members default to `Available`. |

## 4. Realtime updates

Channels consumer `TeamAvailabilityConsumer`
(`dashboard/Team/consumers.py`):

- Path `ws/team/availability/<YYYY-MM-DD>/` (routed via
  `cr_process_automation/asgi.py` + `dashboard/routing.py`).
- **Admin/Validator only** — the connect handshake closes with `4403`
  otherwise; a malformed date closes with `4400`.
- Group `team_availability_<date>`; broadcasts
  `{"type": "availability.update", "payload": {date, entries, updated_by,
  at, client_nonce}}`.
- Client JS opens the WebSocket with **backoff reconnect** and falls back to
  **5-second polling** of `?format=json` when WebSockets are unavailable
  (e.g. under the WSGI launcher, which cannot serve WebSockets).
- **Dirty inputs are protected**: a field the local user edited but has not
  submitted is never overwritten by a remote broadcast.

## 5. Deployment notes

- WebSockets require an ASGI server:
  `python -m daphne -b 0.0.0.0 -p 9000 cr_process_automation.asgi:application`.
- Channel layer defaults to Django's `InMemoryChannelLayer`; set
  `CHANNEL_REDIS_URL` to switch to `channels_redis` for multi-process
  deployments. With the default in-memory layer, the single-worker
  constraint applies to WebSocket traffic too.
- Under plain WSGI (Waitress/Gunicorn) the page works through the polling
  fallback; updates simply arrive on the next poll instead of instantly.

## 6. Validation edge cases

- Status must be one of the four choices; anything else is rejected before
  the write.
- `date` must be `YYYY-MM-DD`; malformed values fall back to the requested
  default (today) for reads and are rejected for writes.
- The unique `(user, date)` constraint makes the bulk update idempotent —
  re-submitting the same day is an upsert, never a duplicate.
- Broadcast failures are logged and swallowed; they never fail the request.

## 7. Holiday calendar & Team Calendar

- **`HolidayCalendar`** (`holiday_calendar` table, migration
  `0017_holiday_calendar_and_office`): `date`, `name`, `office_location`,
  `year`, `source`, unique per `(date, office_location)`. Users have an
  `office_location` profile field that selects their calendar.
- **`HolidayMaster`** (`holiday_master` table, migration `0018_holidaymaster`):
  one row per date, shared by **every user regardless of office**. An upload
  writes both this table and the office-specific `HolidayCalendar` rows, and
  `holiday_map_for_range` merges them (an office-specific name wins on the
  same date).
- **Office mapping** (`utils/office_mapping.py`, single source of truth):
  `DEL/HR`, `DELHR`, `Delhi`, `Haryana` -> `India - Gurugram`;
  `UP /Noida/ Uttrakhand`, `UP.Noida/ Uthakhand` -> `India - Noida`;
  `AP / Tel`, `AP / Tal`, `Telangana` -> `India - Hyderabad`;
  `TN`, `Tamil Nadu` -> `India - Chennai`; `West Bengal` -> `India - Kolkata`;
  `MH /Pune/Goa/Guj / MP/ CG`, `MH /Puna/Dha/Guj / MHI CO` -> `India - Pune`
  (Mumbai is served by the same Maharashtra column);
  `KK`, `Karnataka` -> `India - Bengaluru`. `Punjab`, `J&K` (`J.BK`), `HP`,
  `RAJ`, `Kerala` (`Karala`), `Odisha`, `Bihar / JHK` (`JNK`) and `NESA` stay
  region labels; unknown labels pass through cleaned. Migration
  `0019_canonicalise_holiday_offices` re-keys existing rows (merging duplicates).
- For a **selected office**, only that office's calendar is shown. The shared
  global calendar is a fallback (marked `(global)`) used only when the office
  has no calendar at all; another office's holidays are never displayed.
- **Weekends are derived, never stored**: Saturday/Sunday are non-working days
  on every week (`utils/working_days.is_weekend`).

```mermaid
flowchart TD
    D["Each date in the selected range"] --> W{"Saturday or Sunday?"}
    W -- yes --> Weekend["Weekend bucket"]
    W -- no --> H{"In HolidayCalendar?"}
    H -- yes --> Holiday["Holiday bucket"]
    H -- no --> Working["Working-day bucket"]
```

- **Importing the Ericsson calendar** (Excel/CSV/PDF, tolerant row parser;
  PDF tables extracted with `pdfplumber`, handling the EGI PDF's
  `Occassion` spelling and its "Please note ... highlighted in orange"
  footnote cell):
  - `python manage.py sync_holidays --file Holidays.xlsx --office India`
  - `python manage.py sync_holidays --url "<ERIlink URL>" --cookie "<session>" --office India`
    (or `--cookie-file cookies.txt`, or the `ERICSSON_HOLIDAY_URL` /
    `ERLINK_COOKIE` env vars; `--year` defaults to the current year,
    `--dry-run` parses without writing).
  - Or upload the file on **Team Availability** (`/team/availability/`, Admin/Validator):
    `POST /api/team/holidays/upload/` with `holiday_file`, `office`, `year`
    (Excel/CSV/PDF; button "Import EGI Holidays"). ERIlink sync is CLI-only
    now (`sync_holidays --url`); the page no longer exposes it.
- **Team Availability page** (`team_availability` access key, Validator+): the
  month grid (Monday first) marking imported holidays and every weekend, an
  office filter (Ericsson office list + DB values), the EGI file import only
  (button "Import EGI Holidays"; the ERIlink sync was removed from the
  frontend and is CLI-only), and a day panel to edit each member's
  Available/Absent/Buffer/Training status for the selected day (same
  bulk-upsert endpoint as before). On holiday/weekend dates with no saved
  row, each member defaults to **Absent** (a saved row overrides it); the
  first modification opens the `#ta-holiday-warning` confirmation —
  changes override the default and count in analysis — with **Cancel**
  reverting the edits and **Proceed** continuing.
  `?format=json&date=` remains the polling list endpoint; `/team/calendar/`
  is a legacy 302 redirect to this page.
- **Availability date window** (`api/team/availability/bulk-update/`): past 5
  years always; the future only 1 day ahead - **except weekends and imported
  holidays, which may be planned until the end of the next year**.
- **Minor UI**: custom file picker on the import form (styled **Choose file**
  label + the selected filename, `#holiday-file-name`); all nav pages share
  a subtle gradient canvas on `.module-content-card` in `style.css`
  (light + dark variants, inspired by the login page) - Team Availability
  keeps only card-level gradients on top, with dark-theme ones scoped to
  `[data-theme="dark"] .ta-page` / `.ta-analysis-page`.
