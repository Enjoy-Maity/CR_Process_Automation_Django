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

- **`/team/availability/`** (entry): date picker (bounded: at most 1 day in
  the future, 5 years back), one row per active member with a segmented
  status control (Available/Absent/Buffer/Training) and a note field,
  **All Available** bulk button, **Submit**, a live connection indicator and
  toast on updates.
- **`/team/availability/analysis/`**: **Today / 1M / 3M / 6M / 1Y** range
  buttons (reusing the region-tab-btn style), KPI cards, and a per-member
  table with CSS percentage bars.

Both pages are gated `@access.module_access("team_availability")` /
`"team_availability_analysis"` (Validator and above).

## 3. APIs

| Endpoint | Contract |
| --- | --- |
| `POST /api/team/availability/bulk-update/` | Body: `date` + per-member `{user_id, status, note}` rows. Validates every row, then performs a **batch upsert** via `bulk_create(update_conflicts=True)` inside one `transaction.atomic(using="default")`; sets `updated_by`. Broadcasts the change **after the transaction commits**, so a rolled-back write is never announced. Echoes a `client_nonce` so the originating tab can ignore its own echo. |
| `GET /api/team/availability/analysis/?range=day\|1m\|3m\|6m\|1y[&date=]` | Aggregates over an **exact N-day inclusive window** ending at the selected date (`ANALYSIS_RANGE_DAYS`: day=1, 1m=30, 3m=90, 6m=180, 1y=365). Returns KPI counts and per-member totals. |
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
- **Weekends are derived, never stored**: Saturday/Sunday are non-working days
  on every week (`utils/working_days.is_weekend`).
- **Importing the Ericsson calendar** (Excel/CSV, tolerant row parser):
  - `python manage.py sync_holidays --file Holidays.xlsx --office India`
  - `python manage.py sync_holidays --url "<ERIlink URL>" --cookie "<session>" --office India`
    (or `--cookie-file cookies.txt`, or the `ERICSSON_HOLIDAY_URL` /
    `ERLINK_COOKIE` env vars; `--year` defaults to the current year,
    `--dry-run` parses without writing).
  - Or upload the file on **Team Availability** (`/team/availability/`, Admin/Validator):
    `POST /api/team/holidays/upload/` with `holiday_file`, `office`, `year`.
- **Team Availability page** (`team_availability` access key, Validator+): the
  month grid (Monday first) marking imported holidays and every weekend, an
  office filter (Ericsson office list + DB values), holiday import/ERIlink
  sync, and a day panel to edit each member's Available/Absent/Buffer/Training
  status for the selected day (same bulk-upsert endpoint as before).
  `?format=json&date=` remains the polling list endpoint; `/team/calendar/`
  is a legacy 302 redirect to this page.
- **Availability date window** (`api/team/availability/bulk-update/`): past 5
  years always; the future only 1 day ahead - **except weekends and imported
  holidays, which may be planned until the end of the next year**.
