# Frontend UI: theme, tables, dates, motion, and favicon

This document covers the presentation layer only. Backend contracts and task
behaviour remain in [`TECHNICAL_BACKEND.md`](TECHNICAL_BACKEND.md) and
[`TEAM_HANDOVER.md`](TEAM_HANDOVER.md).

## 1. Goals

![Team Availability in dark theme](images/team-availability.png)

- Keep the existing dense operations-console layout.
- Make task state the loudest signal on the page.
- Add a real Light/Dark choice without changing server-rendered content.
- Use motion only when it explains a state change.
- Keep the login page visually consistent with the signed-in shell.

## 2. File map

| File                                                                                                         | Status   | Responsibility                                                                                                                                                                                                                                    |
| ------------------------------------------------------------------------------------------------------------ | -------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `dashboard/static/dashboard/js/theme.js`                                                                   | New      | Theme choice, persistence, system fallback, toggle state, storage sync, and `theme-color` meta sync.                                                                                                                                            |
| `dashboard/static/dashboard/js/date_display.js`                                                            | New      | Stable `2-Nov-2026` display over every native date input while keeping ISO values for forms.                                                                                                                                                    |
| `dashboard/static/dashboard/css/theme.css`                                                                 | New      | Shared theme-toggle control used by the app shell and login page.                                                                                                                                                                                 |
| `dashboard/templates/dashboard/theme_toggle.html`                                                          | New      | Accessible sun/moon toggle markup.                                                                                                                                                                                                                |
| `dashboard/static/dashboard/css/style.css`                                                                 | Modified | Single stylesheet: semantic colour/space tokens for both themes, a four-role button taxonomy, modern tables, date field, NIAM surfaces.                                                                                                           |
| `dashboard/static/dashboard/js/dashboard.js`                                                               | Modified | Live-status classes, log-entry animation trigger, download-ready confirmation, overlay open state.                                                                                                                                                |
| `dashboard/templates/dashboard/base_main.html`                                                             | Modified | Pre-paint theme bootstrap, shared theme assets, header toggle, live-region attributes, deferred scripts, date display script. Exposes `body_class`, `top_nav`, and `footer` blocks so a page can drop the titlebar links or bottom panels.  |
| `dashboard/templates/dashboard/admin_dashboard.html`                                                       | New      | Staff operations dashboard: region board, task health, live now, recent runs, and per-user log viewer. Overrides `body_class`/`top_nav`/`footer` to hide the Home/Dashboard/Contact-us links and the Running Task / Task Log Events footer. |
| `cr_process_automation/templates/admin/base_site.html`                                                     | New      | Django admin override for `/admin/models/`: loads the admin theme, bridges the app's saved theme into the admin's colour mode, and keeps the product branding.                                                                                  |
| `dashboard/static/dashboard/css/admin_theme.css`                                                           | New      | Maps Django's admin CSS variables, surfaces, tables, forms, buttons, messages and login page onto the app palette for both themes.                                                                                                                |
| `dashboard/templates/dashboard/login.html`, `password_form.html`                                         | Modified | Theme bootstrap, toggle, dark login treatment, entrance motion, favicon, tokenised forms.                                                                                                                                                         |
| `dashboard/templates/dashboard/home.html`                                                                  | Modified | Theme-safe planning filters and status markup.                                                                                                                                                                                                    |
| `dashboard/templates/dashboard/niam_template_db.html`, `night_execution.html`, `niam_credentials.html` | Modified | Theme-token NIAM panels and wrapping notes instead of inline light colours.                                                                                                                                                                       |
| `dashboard/templates/dashboard/region_crs.html`                                                            | Modified | Tokenised Region CR table plus tab-driven region editability (§5.1).                                                                                                                                                                             |
| `dashboard/templates/dashboard/*_analysis.html`, `dashboard.html`, `vendor_dashboard.html`             | Modified | Analytics pages use the shared tokens and theme-aware Chart.js chrome.                                                                                                                                                                            |
| `dashboard/templates/dashboard/iframe_*.html`                                                              | Modified | Overlay/notice pages use tokens and the pre-paint theme script.                                                                                                                                                                                   |
| `dashboard/templates/dashboard/team_availability*.html` | New | Daily availability entry (segmented status + note per member, All Available, live indicator/toast) and analysis pages (range buttons, KPI cards, CSS bars). |
| Mail Center / Mail ID Database templates | New | Compose form with recipient datalist, plain/HTML toggle with sandboxed preview, live queue + bridge status; recipient directory CRUD. |
| `dashboard/templates/dashboard/403.html` | New | Friendly access-denied page rendered by `dashboard/access.module_access`, keeping the user's own navigation. |
| `dashboard/static/dashboard/css/*.css` | Modified | Design-token refresh (Ericsson blue primary, blue-slate dark parity, spacing/type/radius/shadow/motion scales, focus rings) and modernized components; visual-only, JS hooks preserved. |
| `README.md`, `docs/*.md`                                                                                 | Modified | Discoverability and maintenance notes.                                                                                                                                                                                                            |

## 3. Change flow

```text
Request
  -> base_main.html / login.html
       -> inline pre-paint script reads localStorage["cr-theme"]
       -> <html data-theme="light|dark">
       -> style.css tokens resolve for that theme
  -> theme.js
       -> syncs toggle aria-pressed / label
       -> click toggles and persists
       -> system preference is used only when no explicit choice exists
  -> date_display.js
       -> wraps each input[type="date"]
       -> shows 2-Nov-2026 while the input keeps YYYY-MM-DD
       -> mirrors values restored by page scripts
  -> dashboard.js
       -> polls task state
       -> adds is-live to active statuses
       -> animates only a changed log head
       -> confirms a newly available download
       -> marks the auth overlay open before animating the modal
```

The pre-paint script is intentionally inline: waiting for `theme.js` would cause
a light flash before dark styles apply.

## 4. Theme contract

- Storage key: `localStorage["cr-theme"]`.
- Valid values: `light`, `dark`.
- If the key is absent or unreadable, the app follows
  `prefers-color-scheme`.
- The explicit choice wins over later system changes.
- The same key is shared by the signed-in shell and the login page.
- `theme.js` also listens for the `storage` event so a second tab follows the
  first tab's choice.

## 5. Design tokens

Both themes are grounded in the Ericsson palette: **Ericsson Blue**
`#0082C6`, **Ericsson Dark Blue** `#002561` and white, with the digital
accents `#1174E6` (focus / accent), `#0069C2` (link / hover) and `#48A8FA`
(links on dark). Light mode is a white/blue operations console; dark mode is
built on navy surfaces derived from Ericsson Dark Blue so it reads as the same
product at night rather than a dimmed copy.

| Role           | Light       | Dark        |
| -------------- | ----------- | ----------- |
| App background | `#f1f3f8` | `#14181f` |
| Surface        | `#ffffff` | `#1b212b` |
| Raised surface | `#f8fafc` | `#202732` |
| Primary        | `#0082c6` | `#48a8fa` |
| Text           | `#2e3440` | `#eceff4` |
| Muted          | `#4c566a` | `#aab6c6` |
| Border         | `#dbe1ea` | `#303a48` |
| Success        | `#09844c` | `#4ade80` |
| Warning        | `#ad5f04` | `#fbbf24` |
| Danger         | `#cc2828` | `#f87171` |

Dark form fields use dedicated tokens so every control stays findable on the
dark ground: fill `--field-bg: #232c38`, border `--field-border: #9aa7bc`
(measured 5.5-7.3:1 on field/card/raised/page surfaces - clears WCAG
1.4.11's 3:1), text `#eceff4` (12.2:1), placeholder `#a3b0c3` (6.4:1).
Borders are split by job: `--border` is a decorative divider, `--border-strong`
outlines controls.

The command bar is a calm Ericsson Dark Blue band (a tight dark-blue gradient)
in both themes, with ghost icon controls; only the current page gets a filled
white pill. Checkboxes and radios are custom-drawn from the same tokens, so
they look identical in both themes and on every OS. Status chips use soft
tinted backgrounds with a matching border and text colour instead of solid
saturated fills. Tables use a quiet raised header,
row dividers instead of a full grid, sticky headers inside scroll regions,
and tabular numerals for counts. Buttons share a single radius/weight system
and differ only by role colour (start, fetch, save, download, sort). NIAM
panels use the same tokens, so dark mode no longer inherits the old inline
`#f7f9fc` panel or the non-wrapping note class.

Typography is local-first: a system-UI stack (`Segoe UI`/`system-ui`) for the
interface and `Cascadia Code`/`Consolas` for log and approval-code data. No
external font is loaded.

Buttons no longer carry per-page ad-hoc colours. Every action maps to one of four
token roles, so light/dark, hover, and disabled states resolve from the same
variables:

| Role     | Tokens               | Used for                                          |
| -------- | -------------------- | ------------------------------------------------- |
| Primary  | `--btn-primary-*`  | The main action on a panel (Apply Filter, Start). |
| Neutral  | `--btn-neutral-*`  | Browse / fetch / filter / sort actions.           |
| Caution  | `--btn-caution-*`  | Upload and other write-back actions.              |
| Positive | `--btn-positive-*` | Download and other confirm/save actions.          |

### Region editability (Region CRs)

The Region CRs table renders a cell as a control when either:

- the row is missing its **region** or **circle** — every logged-in user may edit
  it so that metadata can be completed; once both values are saved the row
  follows the normal region rules; or
- the row's region is in the persisted selection and nobody else holds its lock.

The region tabs (`North`/`West`/`East`/`South`) drive that selection from this page:

- Clicking a tab first acquires the region's cross-user lock, then adds the
  region to the session selection via `POST /api/region-selection/` and
  re-renders its rows as editable controls, so edit access no longer requires
  returning to CR Planning. If another user holds the lock, the tab and its rows
  stay read-only and the holder's name is shown.
- The page renews its locks on the same 3s heartbeat as CR Planning, and that
  heartbeat now runs on every logged-in page: navigating away from CR Planning
  no longer releases a user's locks (the old unload release left a gap in which
  a second user could take a region, making the checkboxes flicker on return).
  The Save button is enabled when at least one loaded row is editable (a
  selected region that is not locked by someone else, or a row missing
  region/circle). The save endpoint rejects assigned rows whose region is
  locked by another user.
- Tabs for regions that are not editable stay muted (`unselected-region-tab`) and
  their rows render as plain text; a tooltip explains how to enable them.
- A read-only role sees every tab muted but can still edit rows missing region or
  circle; the note explains this exception.
- When edits are saved, the page first awaits the pending selection write before
  posting, because the save endpoint authorises each assigned row against the
  server-side selection.
- Rows keep a fixed height: long display values wrap inside the cell with a thin
  vertical scrollbar, and the column widths from the colgroup stay unchanged.
  Editable inputs and textareas scroll internally instead of growing the row.

### CR Planning region filter

- The `Regions` label is a plain flex item (`span.planning-regions-label`)
  inside a `role="group"` container instead of a `<legend>` inside a flex
  `<fieldset>`, which browsers lay out inconsistently — the gap between the
  label and the checkboxes is now deterministic.
- The region checkboxes render server-side with their persisted state, so the
  page shows the correct selection before any network call. The async
  `/api/region-selection/` fetch only reconciles selections changed in another
  tab, and it hands all checkbox mutation to
  `RegionLocks.syncPersistedSelection()`, which mutates under the same suppress
  flag as the lock map. The restore therefore never fights the 3s lock
  heartbeat, which is what flickered the selected regions when simultaneous
  users navigated between pages.

### Task log panel

- Every line in the footer Task Log Events panel is prefixed with the logged-in
  user's username and timestamp (`[username] message ---- datetime`) and is
  filtered to that user's session, so no common or cross-user logs appear.
- The same lines are appended to `logs/user_logs/<username>.log` server-side.

### Running task stack and Start buttons

- The footer Running Task panel is a stack: one row per active run of the
  logged-in user, oldest first and newest last. A run is removed from the stack
  as soon as its runtime status becomes `Completed` or `Failed`.
- Start buttons stay disabled for the whole life of that user's run - including
  password/OTP waits - and re-enable only when the task ends. The disabled state
  is rendered server-side (`is_active`) so it survives navigation, and the
  500 ms poll keeps it in sync.
- A blocking alert (e.g. Microsoft rejected the ITSM password) is acknowledged
  on the server when the user presses OK, so navigating away and back does not
  reopen it. Region CRs rows also keep a fixed height: long values wrap inside
  the cell with a thin vertical scrollbar, and the configured column widths do
  not change.
- Night Execution reuses the same overlay for password, OTP, Authenticator
  approval code and blocking alerts while a status-fetch job is running.

### Operations dashboard (`/admin/`)

- Staff-only page built on `base_main.html` with the `top_nav` and `footer`
  blocks emptied, so it has no Home/Dashboard/Contact-us links and no Running
  Task / Task Log Events panels.
- Plain anchors, the night date input, the user select, and the buttons all use
  the shared theme tokens. "Manage data" links to Django's model admin at
  `/admin/models/`.
- The page polls `/api/admin/dashboard-data/` every 10 s and re-renders only
  sections whose JSON signature changed.
- The User logs panel lists active users plus usernames that still have log
  files, fetches `/api/admin/user-logs/`, and shows newest-last lines with a
  Live log file / Saved run history label.

### Header icon navigation

- The primary links (Home, Dashboard, Contact us, and the staff-only Admin dashboard) are icon links with themed tooltips; each keeps an `aria-label`. The right side mirrors this with the theme toggle, identity chip, change-password key and logout icon. Tooltips appear on hover and `:focus-visible`.
- `/home/` is the intermediary launcher: it lists the modules allowed for the signed-in user's role (Admin / Validator / Night-SPOC / Executor), and the shared sidebar is filtered with the same table (`dashboard/access.py`). Unknown or blank roles keep every non-staff module so legacy accounts are not locked out. CR Planning itself moved to `/planning/`.
- The Contact Us destination is a real page (`/contact-us/`) with one card per PS-CORE contact (name, mailto email, phone placeholder).
- Staff users get the Admin dashboard anchor in the header; non-staff users never see it.

### Django model admin (`/admin/models/`)

- `templates/admin/base_site.html` (project template dir, searched before
  Django's own admin templates) extends `admin/base.html` and loads
  `dashboard/css/admin_theme.css` after Django's CSS.
- The theme maps Django's admin variable contract (`--primary`,
  `--header-bg`, `--body-bg`, `--link-fg`, `--button-bg`, message colours,
  …) onto the same palette as the rest of the app. The header keeps the app's
  Ericsson Dark Blue treatment, modules become rounded surface cards, and
  tables, forms, buttons, messages, the nav sidebar, popups and the login page
  follow the same tokens.
- Section caption bars are quiet surface strips (not saturated blue blocks),
  the logout control is neutral like the app header, and the dark admin theme
  uses the same charcoal surfaces as the app, so `/admin/models/` feels like
  the same product in both themes.
- The admin's colour mode is bridged to `localStorage["cr-theme"]`:
  opening `/admin/models/` applies the app's saved light/dark choice, and
  using the admin's own theme toggle writes the result back. With neither
  saved, the admin keeps Django's `auto` (OS) behaviour.
- `admin.site.site_header`, `site_title` and `index_title` are set in
  `dashboard/admin.py`, so the model admin is branded as the same product.

### Status highlighting (CR Wise Status)

The CR Wise Status table highlights the four task-status columns
(`CR_Hygiene_Checks`, `Install_Test_Plan_Downloads`, `MOP_Attachment`,
`CR_Approvals`) in both themes:

| Value                                                                  | Light theme                       | Dark theme                          |
| ---------------------------------------------------------------------- | --------------------------------- | ----------------------------------- |
| `Success` / `Successful`                                           | Green background, dark green text | Dark green background, success text |
| `Unsuccess` / `Unsuccessful` / `Fail` / `Failed` / `Failure` | Red background, dark red text     | Dark red background, danger text    |
| `Pending`                                                            | Amber background, brown text      | Dark amber background, warning text |

The cell class is applied only to those columns, and the table-cell selectors
(`.region-cr-table td.status-cell-*`) override the default cell background.
Unknown non-empty values keep the red failure treatment so unexpected states
are not silently presented as healthy.

### Date display

Every `input[type="date"]` is wrapped by `date_display.js`. The visible label is
formatted as `2-Nov-2026`; the underlying input still holds `YYYY-MM-DD`, so
existing fetch/save payloads and restored session state are unchanged. The
script mirrors direct `input.value = ...` assignments used by page restore
functions. The native picker remains available through the full-field click
target, and keyboard focus shows the shared focus ring.

### CR History table

Rows keep a fixed height. Long cell values wrap and scroll vertically inside the
cell (thin themed scrollbar) instead of stretching the row or being truncated,
so the table stays scannable while every value remains reachable.

- **Sortable headers** with a sort icon (`⇅` idle, `▲` ascending, `▼`
  descending) and `aria-sort`; **Execution Date ascending is the default**.
  Dates compare chronologically (`dd-mm-yyyy` is normalised first) and
  `Node Count` compares numerically.
- **Read-through cache** between the fetched data and the table: a selection
  (date/period + regions) is kept in memory for 5 minutes (max 20 entries) and
  re-rendered instantly with a `(cached)` note. The **Refresh** button bypasses
  the cache and refetches.
- **Date and period are mutually exclusive** but never disabled: choosing a date
  unchecks the interval buttons, choosing an interval clears the date.

### Role-based navigation (hub, sidebar, 403)

- `/home/` renders `nav_sections_for_user()` from `dashboard/access.py` as
  stacked, scrollable sections of cards — no dropdowns. Each card shows the
  entry label, icon and description for a module the signed-in role may open.
- The module sidebar is grouped by the same sections in registry order, with a
  per-entry icon inside a rounded icon tile and the entry label. It is
  collapsible via the chevron toggle: collapsed it becomes an icon-only rail
  (still navigable, thin custom scrollbar), the chevron flips to point
  outward, and the state persists in `localStorage["cr-sidebar-collapsed"]`.
  In the rail, hovering or focusing an icon shows the entry label in a
  JS-positioned, body-level tooltip (so it is not clipped by the sidebar's
  scroll container). On narrow viewports (< 980 px) the expanded sidebar is a
  drawer and the collapsed state is a compact bar.
- Unknown or blank roles are treated as Executor (fail closed), and the
  header keeps the staff-only Admin anchor. A denied page renders
  `dashboard/403.html` with the required role and the user's own navigation
  intact, so a blocked user can still reach everything they are allowed to
  open.

### Team availability UI

- Entry page (`/team/availability/`): a date picker, one row per active
  member with a segmented Available/Absent/Buffer/Training control and a note
  field, an **All Available** bulk action, and **Submit**. A live indicator
  shows the WebSocket/polling state, a toast confirms remote updates, and
  inputs edited locally but not submitted are never overwritten by a remote
  broadcast.
- Analysis page (`/team/availability/analysis/`): Today/1M/3M/6M/1Y range
  buttons reuse the `region-tab-btn` style, above KPI cards and a per-member
  table whose share bars are pure CSS (no chart library).

### Mail UI

- Mail ID Database (`/mail/recipients/`): a CRUD table for
  domain/circle/noc scopes with To/Cc lists and an active flag; addresses are
  shown normalized (casefolded). Above the table, the **Outlook mail bridge**
  card checks for the browser extension and the `127.0.0.1:8765` background
  helper and offers "Download browser extension" / "Download client package"
  when either is missing (see `docs/MAIL_SERVICE.md`).
- The Mail Center compose page was removed; the mail job APIs remain for
  backend use.

### UI refresh

- The design tokens were refreshed around the **Ericsson blue primary**, with
  full dark parity in a blue-slate palette. Spacing, type, radius, shadow and
  motion scales are tokenised, shared focus rings are global, and
  `prefers-reduced-motion` support applies app-wide.
- Components were modernized: buttons, cards, sticky zebra tables, forms,
  badges, segmented tabs, sidebar/top bar/footer, modals and empty states,
  with responsive breakpoints at ~1200/980/720 and **no external font
  dependencies**.
- The refresh is visual-only: all JS hooks (ids, data-attributes, class
  names, form fields, script blocks) are preserved.

## 6. Motion contract

| Moment                 | Motion                                                       | Why                                               |
| ---------------------- | ------------------------------------------------------------ | ------------------------------------------------- |
| Initial page load      | Header drops in, content/footer rise once                    | Establishes hierarchy without repeating per card. |
| Active task            | Status dot pulses only for `Running` and auth-wait states  | Motion maps to live work, not decoration.         |
| Log update             | Newest log row slides in only when the log signature changes | Avoids re-animating the same list every poll.     |
| Download becomes ready | One short ring pulse on the button                           | Confirms a state transition.                      |
| Auth overlay           | Fade overlay + small modal rise                              | Explains that focus moved to a dialog.            |
| Buttons                | Short press/hover transition                                 | Gives tactile feedback without moving layout.     |

`prefers-reduced-motion: reduce` collapses all animation and transition
durations to near-zero and disables the live-status pulse.

## 7. Favicon

`base_main.html` already referenced `dashboard/favicon.ico`. The login page now
uses the same icon so the tab is identifiable before sign-in:

```html
<link rel="icon" type="image/x-icon" href="{% static 'dashboard/favicon.ico' %}">
<link rel="shortcut icon" type="image/x-icon" href="{% static 'dashboard/favicon.ico' %}">
```

## 8. Accessibility

- Toggle is a real `<button>` with `aria-pressed`, `aria-label`, and `title`.
- Focus-visible rings are shared across links, buttons, inputs, selects, and
  textareas.
- Running-task and log panels use `aria-live="polite"`.
- Dark palette preserves contrast for text, borders, status labels, and inputs.
- Motion is optional and respects the OS preference.

## 9. Verification

```powershell
cd cr_process_automation
$env:DB_BACKEND="sqlite"
& .venv\Scripts\python.exe manage.py check
& .venv\Scripts\python.exe manage.py makemigrations --check --dry-run
& .venv\Scripts\python.exe manage.py test Tests -t . --exclude-tag=browser -v 1   # non-browser suite
# browser functional tests (own process, file-backed test DB):
$env:DJANGO_TEST_DB_NAME="test_db.sqlite3"; & .venv\Scripts\python.exe manage.py test Tests.dashboard.test_team_functional -t . --tag=browser -v 2
```

For a visual pass, load `/login/`, `/home/`, `/planning/`, `/dashboard/`, `/admin/`,
`/niam-template-db/`, and `/region-crs/` in both themes. Check that the login
favicon appears, the toggle survives a reload, every date field reads as
`2-Nov-2026`, the NIAM note wraps, and reduced motion removes the page-load and
pulse animations. On `/admin/`, confirm the titlebar links and bottom footer
are absent, every control follows the theme, and the User logs panel fills
after selecting a user. On `/region-crs/`, confirm that clicking a region tab
turns its rows into editable controls and that unselected tabs stay muted.

In development, WhiteNoise uses Django finders, so source assets are served
without `collectstatic`. Production still requires `collectstatic` as part of
the normal deployment path.
