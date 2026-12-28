# Tests

The suite lives outside the `dashboard` app package so it can be run, tagged
and shipped to CI independently of the application code.

```
Tests/
├── __init__.py
└── dashboard/
    ├── __init__.py
    ├── test_access_roles.py
    ├── test_bridge.py
    ├── test_dashboard.py          # main suite (was dashboard/tests.py)
    ├── test_dead_row_cleanup.py
    ├── test_event_loop.py
    ├── test_holidays.py
    ├── test_mail.py
    ├── test_security.py
    ├── test_team.py
    └── test_team_functional.py    # browser tests, tagged "browser"
```

## Run

From `cr_process_automation` with the project venv:

```powershell
# Everything except the browser tests (default in-memory SQLite test DB)
$env:DB_BACKEND = "sqlite"
..\.venv\Scripts\python.exe manage.py test Tests -t . --exclude-tag=browser -v 1

# Browser functional tests: own process + file-backed test DB
$env:DJANGO_TEST_DB_NAME = "test_db.sqlite3"
..\.venv\Scripts\python.exe manage.py test Tests.dashboard.test_team_functional -t . --tag=browser -v 2
Remove-Item Env:DJANGO_TEST_DB_NAME
```

The browser tests drive Team Availability in Playwright Chromium from
`cr_process_automation/pw-browsers` (`BROWSER_PATH`) against Django's live
server. They are skipped automatically when no Chromium build is installed.
`DJANGO_TEST_DB_NAME` opts into a file-backed test database because the default
in-memory shared-cache SQLite DB deadlocks the live-server threads; it is
gitignored and scoped to this command only.

## CI

`.github/workflows/tests.yml` runs both commands on `windows-latest` (plus
`manage.py check`) after `uv sync` and a Chromium install into `pw-browsers`.
