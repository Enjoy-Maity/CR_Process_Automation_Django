# Role Access & Navigation

Scope: how roles gate pages, APIs, the home hub and the sidebar. Source of
truth is `cr_process_automation/dashboard/access.py`. For the backend endpoint
map see [`TECHNICAL_BACKEND.md`](TECHNICAL_BACKEND.md); for the visual shell
see [`FRONTEND_UI.md`](FRONTEND_UI.md).

## 1. Role hierarchy

Roles form a **linear hierarchy** (lowest rank first):

```text
Executor (0) < Night-SPOC (1) < Validator (2) < Admin (3)
```

```mermaid
flowchart LR
    Executor["Executor (0)"] --> NightSPOC["Night-SPOC (1)"]
    NightSPOC --> Validator["Validator (2)"]
    Validator --> Admin["Admin (3)"]
```

- **Admin is a superset of all lower roles** — a section gated at
  `min_role: Validator` is open to Validators *and* Admins.
- Unknown or blank roles rank as **Executor** (fail closed to the smallest
  role, never to a wider one).
- `staff_only: True` entries additionally require `user.is_staff`;
  **`is_superuser` does not bypass the hierarchy**.
- The registry self-validates at import (`_validate_registry_roles()`), so a
  role-constant or `min_role` typo fails fast instead of silently widening
  access.

## 2. The `NAV_SECTIONS` registry

One ordered registry drives **every** surface: the home hub cards, the sidebar
groups, and the server-side page/API enforcement. Adding or removing a page
for a role is a **one-row change**.

| Section (order) | `min_role` | Entries |
| --- | --- | --- |
| Administration | Admin | Admin Dashboard (`admin_dashboard`, `in_menu: False`, `staff_only: True`) |
| Validator Tasks | Validator | CR Planning, CR-Wise Status, CR History, Region CRs, NIAM Template Database, NIAM Credentials |
| Team Management | Validator | Team Availability, Team Availability Analysis |
| Mail | Validator | Mail Center (**API only, no page**), Mail ID Database |
| Night-SPOC Tasks | Night-SPOC | Night-SPOC Dashboard (`night_spoc`) |
| Executor Tasks | Executor | Night Execution, CR Execution, ITSM Tasks, NIAM Ticket Status |
| Analytics | Night-SPOC | Analytics Workspace (`dashboard`, `in_menu: False`, `home_hidden: True` - opened from the top-bar chart icon), Vendor Wise Analysis, CR Success Rate, Team Performance, Automation CR Analysis |
| Miscellaneous | Executor | Change Password (`in_menu: False`), Contact Us |

Entry fields: `key`, `label`, `url_name`, `icon`, `description`, optional
`in_menu` (default `True`), `staff_only` (default `False`) and `api_only`
(default `False`, hides the entry from every navigation surface while its key
stays usable by `module_access_json`). Section-level `min_role` applies to
every entry in it.

**Ownership rule:** when the same page is reachable by several roles, it is
listed once - in the highest-priority role's section, in this priority order:
`Admin > Validator > Night-SPOC > Executor > Miscellaneous`. The sections in
`NAV_SECTIONS` follow that order, and `nav_sections_for_user()` additionally
de-duplicates entry keys as a safeguard.

Helper API: `user_role()`, `role_rank()`, `role_at_least()`,
`required_role_for()`, `allowed_module_keys()`, `modules_for_user()` (flat,
registry order), `menu_items_for_user()` (sidebar, `in_menu` only),
`nav_sections_for_user()` (sections with only allowed entries, empty sections
omitted).

## 3. Enforcement decorators

Two decorators gate views by registry key; both send anonymous users to the
login page preserving `?next=`:

| Decorator | Used for | Failure behaviour |
| --- | --- | --- |
| `@access.module_access(key)` | Page-render views | `403` rendering `dashboard/templates/dashboard/403.html` with the module label, required role and the user's own nav so the page stays navigable. |
| `@access.module_access_json(key)` | Module-owned data APIs | `403` `JsonResponse` `{"error": "forbidden", "required_role": "<min_role>"}`. |

An unknown `key` raises `ValueError` at decoration time. The wrapper also
exposes `module_access_key` / `module_access_json_key` for introspection.

**Deliberately ungated endpoints** (no registry key): task lifecycle APIs
(`/api/task/start/`, `/api/task/dashboard-data/`, submit-otp/password,
acknowledge-alert), self-service endpoints (`/api/user/update-password/`,
`/api/user/update-niam-credentials/`, `/api/niam/save-changes/` row checks),
and `/health`. They stay open to every logged-in user because their own
ownership checks — run ownership, self-service, region locks — are the real
guard; a role gate there would break executors working their own CRs.

## 4. Home hub and sidebar

- **Home hub (`/home/`)** renders `nav_sections_for_user()` as stacked,
  scrollable sections of cards — no dropdowns. Each card shows the entry
  label, icon and description.
- **Sidebar** (module pages extending `base_module.html`) is grouped by
  section in registry order. It is collapsible; the collapsed state persists
  in `localStorage["cr-sidebar-collapsed"]`. On narrow viewports it becomes a
  responsive drawer.
- The 403 page uses the same nav context, so a denied user still sees and can
  reach everything they *are* allowed to open.

## 5. Navigation surface changes

- New scaffold pages (placeholder content, full shell + nav):
  `/execution/` (**CR Execution**), `/itsm-tasks/` (**ITSM Tasks**),
  `/niam-ticket-status/` (**NIAM Ticket Status**).
- `/night-spoc/` was upgraded from an intentionally blank placeholder to the
  **Night-SPOC Dashboard**, which now hosts the planned-CR board (with ITSM
  status fetch) and the NIAM tickets for the T+1 execution date.

## 6. Adding / removing a page for a role

1. Add (or remove) one entry row in the target section of `NAV_SECTIONS`
   (`key`, `label`, `url_name`, `icon`, `description`, optional
   `in_menu`/`staff_only`).
2. Register the URL in `dashboard/urls.py` and implement the view.
3. Decorate the page view with `@access.module_access("<key>")` and any
   module-owned data APIs with `@access.module_access_json("<key>")`
   (keep `@login_required` outside the JSON decorator so anonymous callers
   keep the standard login redirect).

The home hub, sidebar, 403 context and enforcement all update from the single
registry row — no other surface needs touching.

## 7. Role-scoped feature layout

For further role-based features and applications, organise files by role in
the hierarchy instead of mixing them into shared modules:

```
cr_process_automation/dashboard/features/<role_key>/
├── views.py            # pages and JSON APIs for that role
├── urls.py             # included from dashboard/urls.py
├── tasks/              # task modules owned by the role
├── templates/dashboard/<role_key>/
└── static/dashboard/<role_key>/

cr_process_automation/Tests/dashboard/features/<role_key>/
└── test_*.py           # tests mirror the feature tree
```

- `<role_key>` follows the hierarchy in section 1 (`executor`,
  `night_spoc`, `validator`, `admin`).
- Cross-role/shared code stays in `dashboard/utils/`, `dashboard/models.py`
  and `dashboard/access.py`.
- Folder placement is organisation only: every page/API still needs
  `@access.module_access(...)` / `@access.module_access_json(...)` as in
  section 6.
