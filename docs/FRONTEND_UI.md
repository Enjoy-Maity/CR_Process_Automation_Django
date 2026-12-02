# Frontend UI: theme, tables, dates, motion, and favicon

This document covers the presentation layer only. Backend contracts and task
behaviour remain in [`TECHNICAL_BACKEND.md`](TECHNICAL_BACKEND.md) and
[`TEAM_HANDOVER.md`](TEAM_HANDOVER.md).

## 1. Goals

- Keep the existing dense operations-console layout.
- Make task state the loudest signal on the page.
- Add a real Light/Dark choice without changing server-rendered content.
- Use motion only when it explains a state change.
- Keep the login page visually consistent with the signed-in shell.

## 2. File map

| File | Status | Responsibility |
|---|---|---|
| `dashboard/static/dashboard/js/theme.js` | New | Theme choice, persistence, system fallback, toggle state, storage sync. |
| `dashboard/static/dashboard/js/date_display.js` | New | Stable `2-Nov-2026` display over every native date input while keeping ISO values for forms. |
| `dashboard/static/dashboard/css/theme.css` | New | Shared theme-toggle control used by the app shell and login page. |
| `dashboard/templates/dashboard/theme_toggle.html` | New | Accessible sun/moon toggle markup. |
| `dashboard/static/dashboard/css/style.css` | Modified | Semantic tokens, dark theme, motion, modern tables/buttons, date field, NIAM surfaces. |
| `dashboard/static/dashboard/js/dashboard.js` | Modified | Live-status classes, log-entry animation trigger, download-ready confirmation, overlay open state. |
| `dashboard/templates/dashboard/base_main.html` | Modified | Pre-paint theme bootstrap, shared theme assets, header toggle, live-region attributes, date display script. |
| `dashboard/templates/dashboard/login.html` | Modified | Theme bootstrap, toggle, dark login treatment, entrance motion, favicon. |
| `dashboard/templates/dashboard/home.html` | Modified | Theme-safe planning filters and status markup. |
| `dashboard/templates/dashboard/niam_template_db.html`, `night_execution.html`, `niam_credentials.html` | Modified | Theme-token NIAM panels and wrapping notes instead of inline light colours. |
| `README.md`, `docs/*.md` | Modified | Discoverability and maintenance notes. |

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

Light mode keeps the existing blue operations identity. Dark mode moves to deep
petrol surfaces with cyan as the signal colour, so the console reads as a
night-shift control room rather than a dimmed copy of the light theme.

| Role | Light | Dark |
|---|---|---|
| App background | `#edf3fa` | `#0a1214` |
| Surface | `#ffffff` | `#101b1e` |
| Raised surface | `#f7f9fc` | `#152428` |
| Primary | `#0a5ea8` | `#67d4e8` |
| Text | `#1b2b3d` | `#e6f1f2` |
| Muted | `#6b7280` | `#94aeb2` |
| Border | `#d5dde8` | `#263c42` |
| Success | `#147d4b` | `#5ee0a0` |
| Warning | `#b45309` | `#f4b860` |
| Danger | `#c62d42` | `#ff8296` |

Tables use a quiet raised header, row dividers instead of a full grid, sticky
headers inside scroll regions, and tabular numerals for counts. Buttons share a
single radius/weight system and differ only by role colour (start, fetch, save,
download, sort). NIAM panels use the same tokens, so dark mode no longer inherits
the old inline `#f7f9fc` panel or the non-wrapping note class.

Typography is local-first: `Aptos`/`Segoe UI` for the interface and
`Cascadia Code`/`Consolas` for log and approval-code data. The login page keeps
its existing Manrope face.

### Date display

Every `input[type="date"]` is wrapped by `date_display.js`. The visible label is
formatted as `2-Nov-2026`; the underlying input still holds `YYYY-MM-DD`, so
existing fetch/save payloads and restored session state are unchanged. The
script mirrors direct `input.value = ...` assignments used by page restore
functions. The native picker remains available through the full-field click
target, and keyboard focus shows the shared focus ring.

## 6. Motion contract

| Moment | Motion | Why |
|---|---|---|
| Initial page load | Header drops in, content/footer rise once | Establishes hierarchy without repeating per card. |
| Active task | Status dot pulses only for `Running` and auth-wait states | Motion maps to live work, not decoration. |
| Log update | Newest log row slides in only when the log signature changes | Avoids re-animating the same list every poll. |
| Download becomes ready | One short ring pulse on the button | Confirms a state transition. |
| Auth overlay | Fade overlay + small modal rise | Explains that focus moved to a dialog. |
| Buttons | Short press/hover transition | Gives tactile feedback without moving layout. |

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

```bash
cd cr_process_automation
uv run python manage.py check
uv run python manage.py test dashboard.tests -v 1
```

For a visual pass, load `/login/`, `/home/`, `/dashboard/`, and
`/niam-template-db/` in both themes. Check that the login favicon appears, the
toggle survives a reload, every date field reads as `2-Nov-2026`, the NIAM note
wraps, and reduced motion removes the page-load and pulse animations.

In development, WhiteNoise uses Django finders, so source assets are served
without `collectstatic`. Production still requires `collectstatic` as part of
the normal deployment path.
