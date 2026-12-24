"""Role-based module access for the landing page, sidebar and page views.

One ordered registry (``NAV_SECTIONS``) drives every surface:

* roles form a linear hierarchy: Executor < Night-SPOC < Validator < Admin
  (Admin is a superset of all lower roles);
* unknown or blank roles are treated as Executor;
* ``staff_only`` entries additionally require ``user.is_staff`` (``is_superuser``
  does not bypass the hierarchy);
* sections are displayed in priority order (independent of ``min_role``):
  Admin > Validator > Team Management > Night-SPOC > Mail > Executor >
  Analytics > Miscellaneous.

Adding or removing a page for a role is a one-row change in ``NAV_SECTIONS``.
"""

from __future__ import annotations

from functools import wraps

from django.contrib.auth.views import redirect_to_login
from django.http import HttpResponseForbidden, JsonResponse
from django.template.loader import render_to_string

ROLE_ADMIN = "Admin"
ROLE_VALIDATOR = "Validator"
ROLE_NIGHT_SPOC = "Night-SPOC"
ROLE_EXECUTOR = "Executor"

KNOWN_ROLES = (ROLE_ADMIN, ROLE_VALIDATOR, ROLE_NIGHT_SPOC, ROLE_EXECUTOR)

# Lowest rank first: Executor (0) < Night-SPOC (1) < Validator (2) < Admin (3).
ROLE_ORDER = (ROLE_EXECUTOR, ROLE_NIGHT_SPOC, ROLE_VALIDATOR, ROLE_ADMIN)

NAV_SECTIONS = (
    {
        "key": "administration",
        "label": "Administration",
        "description": "Operations overview, user logs and administration tools.",
        "min_role": ROLE_ADMIN,
        "entries": [
            {
                "key": "admin_dashboard",
                "label": "Admin Dashboard",
                "url_name": "admin_dashboard",
                "icon": "admin",
                "description": "Operations overview, region locks and user logs.",
                "in_menu": False,
                "staff_only": True,
            },
        ],
    },
    {
        "key": "validator_tasks",
        "label": "Validator Tasks",
        "description": "Plan nightly CR work and review CR data before execution.",
        "min_role": ROLE_VALIDATOR,
        "entries": [
            {
                "key": "cr_planning",
                "label": "CR Planning",
                "url_name": "cr_planning",
                "icon": "planning",
                "description": "Pick the night date and regions, then run the planning tasks.",
            },
            {
                "key": "cr_wise_status",
                "label": "CR-Wise Status",
                "url_name": "cr_wise_status",
                "icon": "status",
                "description": "One row per CR with every task status.",
            },
            {
                "key": "cr_history",
                "label": "CR History",
                "url_name": "cr_history",
                "icon": "history",
                "description": "Search past nights and export the history sheet.",
            },
            {
                "key": "region_crs",
                "label": "Region CRs",
                "url_name": "region_crs",
                "icon": "region",
                "description": "Review and edit CR rows region by region.",
            },
            {
                "key": "niam_template_db",
                "label": "NIAM Template Database",
                "url_name": "niam_template_db",
                "icon": "niam",
                "description": "Prepare, edit and raise NIAM tickets.",
            },
            {
                "key": "niam_credentials",
                "label": "NIAM Credentials",
                "url_name": "niam_credentials",
                "icon": "key",
                "description": "Keep your NIAM OLM ID and password current.",
            },
        ],
    },
    {
        "key": "team_management",
        "label": "Team Management",
        "description": "Track who is available today and review team availability trends.",
        "min_role": ROLE_VALIDATOR,
        "entries": [
            {
                "key": "team_availability",
                "label": "Team Availability",
                "url_name": "team_availability",
                "icon": "team",
                "description": "Mark each team member Available, Absent, Buffer or Training for the day.",
            },
            {
                "key": "team_availability_analysis",
                "label": "Team Availability Analysis",
                "url_name": "team_availability_analysis",
                "icon": "line-chart",
                "description": "Review availability trends for the day, month, 3, 6 and 12 months.",
            },
            {
                "key": "team_calendar",
                "label": "Team Calendar",
                "url_name": "team_calendar",
                "icon": "calendar",
                "description": "Month calendar of holidays and weekends with per-day availability editing.",
            },
        ],
    },
    {
        "key": "night_spoc_tasks",
        "label": "Night-SPOC Tasks",
        "description": "Coordinate the night shift.",
        "min_role": ROLE_NIGHT_SPOC,
        "entries": [
            {
                "key": "night_spoc",
                "label": "Night-SPOC Dashboard",
                "url_name": "night_spoc",
                "icon": "moon",
                "description": "Coordination view for the night shift.",
            },
        ],
    },
    {
        "key": "mail",
        "label": "Mail",
        "description": "Maintain the To/Cc recipient directory used by the mail APIs.",
        "min_role": ROLE_VALIDATOR,
        "entries": [
            {
                # API-only: the Mail Center page was removed from the UI; the
                # mail job APIs stay available to backend callers.
                "key": "mail_center",
                "label": "Mail Center",
                "url_name": None,
                "icon": "mail",
                "description": "Mail job APIs for backend integrations (no page).",
                "api_only": True,
            },
            {
                "key": "mail_id_database",
                "label": "Mail ID Database",
                "url_name": "mail_id_database",
                "icon": "database",
                "description": "Maintain To/Cc recipient mail ids per domain, circle and NOC.",
            },
        ],
    },
    {
        "key": "executor_tasks",
        "label": "Executor Tasks",
        "description": "Work assigned CR and ticket tasks during the shift.",
        "min_role": ROLE_EXECUTOR,
        "entries": [
            {
                "key": "night_execution",
                "label": "Night Execution",
                "url_name": "night_execution",
                "icon": "rocket",
                "description": "Work the CRs assigned to you during the night shift.",
            },
            {
                "key": "cr_execution",
                "label": "CR Execution",
                "url_name": "cr_execution",
                "icon": "wrench",
                "description": "Run and track CR execution tasks.",
            },
            {
                "key": "itsm_tasks",
                "label": "ITSM Tasks",
                "url_name": "itsm_tasks",
                "icon": "itsm",
                "description": "Track ITSM tasks and follow-ups.",
            },
            {
                "key": "niam_ticket_status",
                "label": "NIAM Ticket Status",
                "url_name": "niam_ticket_status",
                "icon": "ticket",
                "description": "Check the status of raised NIAM tickets.",
            },
        ],
    },
    {
        "key": "analytics",
        "label": "Analytics",
        "description": "Explore vendor, success rate, team and automation analytics.",
        "min_role": ROLE_NIGHT_SPOC,
        "entries": [
            {
                "key": "dashboard",
                "label": "Analytics Workspace",
                "url_name": "dashboard",
                "icon": "dashboard",
                "description": "Open the analytics workspace and its analysis modules.",
            },
            {
                "key": "vendor_wise_analysis",
                "label": "Vendor Wise Analysis",
                "url_name": "vendor_wise_analysis",
                "icon": "briefcase",
                "description": "Review vendor-wise CR distribution and trends.",
            },
            {
                "key": "cr_success_rate_analysis",
                "label": "CR Success Rate",
                "url_name": "cr_success_rate_analysis",
                "icon": "trending",
                "description": "Review Successful, Cancelled and Rollback CR outcomes.",
            },
            {
                "key": "team_performance_analysis",
                "label": "Team Performance",
                "url_name": "team_performance_analysis",
                "icon": "gauge",
                "description": "Compare team and engineer execution performance.",
            },
            {
                "key": "automation_cr_analysis",
                "label": "Automation CR Analysis",
                "url_name": "automation_cr_analysis",
                "icon": "chip",
                "description": "Analyse automation coverage and CR outcomes.",
            },
        ],
    },
    {
        "key": "miscellaneous",
        "label": "Miscellaneous",
        "description": "Account settings and support contacts.",
        "min_role": ROLE_EXECUTOR,
        "entries": [
            {
                "key": "mail_bridge",
                "label": "Mail Bridge",
                "url_name": "mail_bridge",
                "icon": "plug",
                "description": "Outlook mail bridge status and client downloads for every role.",
            },
            {
                "key": "change_password",
                "label": "Change Password",
                "url_name": "change_password",
                "icon": "lock",
                "description": "Update your application password.",
                "in_menu": False,
            },
            {
                "key": "contact_us",
                "label": "Contact Us",
                "url_name": "contact_us",
                "icon": "support",
                "description": "Reach the PS-CORE automation team.",
            },
        ],
    },
)

def _validate_registry_roles():
    """Fail fast at import time on role constant or section ``min_role`` typos."""
    for name, value in (
        ("ROLE_ADMIN", ROLE_ADMIN),
        ("ROLE_VALIDATOR", ROLE_VALIDATOR),
        ("ROLE_NIGHT_SPOC", ROLE_NIGHT_SPOC),
        ("ROLE_EXECUTOR", ROLE_EXECUTOR),
    ):
        if value not in ROLE_ORDER:
            raise ValueError(f"{name}={value!r} is not in ROLE_ORDER")
    for role in KNOWN_ROLES:
        if role not in ROLE_ORDER:
            raise ValueError(f"KNOWN_ROLES entry {role!r} is not in ROLE_ORDER")
    for section in NAV_SECTIONS:
        min_role = section.get("min_role")
        if min_role not in ROLE_ORDER:
            raise ValueError(
                f"Section {section.get('key')!r} has invalid min_role {min_role!r}; "
                f"expected one of {ROLE_ORDER}"
            )


_validate_registry_roles()

# Fill defaults and build lookup maps once at import time.
ENTRY_BY_KEY: dict = {}
_SECTION_BY_ENTRY_KEY: dict = {}
for _section in NAV_SECTIONS:
    for _entry in _section["entries"]:
        _entry.setdefault("in_menu", True)
        _entry.setdefault("staff_only", False)
        ENTRY_BY_KEY[_entry["key"]] = {
            **_entry,
            "min_role": _section["min_role"],
            "section_key": _section["key"],
        }
        _SECTION_BY_ENTRY_KEY[_entry["key"]] = _section


def user_role(user) -> str:
    return str(getattr(user, "role", "") or "").strip()


def role_rank(role) -> int:
    """Rank index in ``ROLE_ORDER``; unknown or blank roles rank as Executor."""
    value = str(role or "").strip()
    if value in ROLE_ORDER:
        return ROLE_ORDER.index(value)
    return ROLE_ORDER.index(ROLE_EXECUTOR)


def role_at_least(user_role, min_role) -> bool:
    """True when *user_role* is at least *min_role* in the hierarchy."""
    return role_rank(user_role) >= role_rank(min_role)


def required_role_for(key):
    """Minimum role required for entry *key* (``None`` for unknown keys)."""
    entry = ENTRY_BY_KEY.get(key)
    return entry["min_role"] if entry else None


def section_for_key(key):
    """Return the ``NAV_SECTIONS`` section containing entry *key*, or ``None``."""
    return _SECTION_BY_ENTRY_KEY.get(key)


def _entry_allowed(user, entry) -> bool:
    if entry.get("staff_only", False) and not getattr(user, "is_staff", False):
        return False
    return role_at_least(user_role(user), entry["min_role"])


def allowed_module_keys(user) -> set:
    """Keys of all entries *user* may open (including ``in_menu=False`` pages)."""
    return {
        key
        for key, entry in ENTRY_BY_KEY.items()
        if _entry_allowed(user, entry)
    }


def modules_for_user(user) -> list:
    """Flat list of allowed entry dicts, in registry order (backwards compatible).

    ``api_only`` entries (no page) are excluded from navigable lists.
    """
    allowed = allowed_module_keys(user)
    return [
        ENTRY_BY_KEY[entry["key"]]
        for section in NAV_SECTIONS
        for entry in section["entries"]
        if entry["key"] in allowed and not entry.get("api_only", False)
    ]


def menu_items_for_user(user) -> list:
    """Flat sidebar entries (``in_menu`` only), backwards compatible."""
    return [
        {"key": module["key"], "label": module["label"], "url_name": module["url_name"]}
        for module in modules_for_user(user)
        if module.get("in_menu", True)
    ]


def nav_sections_for_user(user) -> list:
    """Sections containing only entries *user* may open, omitting empty sections.

    Sections are emitted in priority order (Admin > Validator > Team Management >
    Night-SPOC > Mail > Executor > Analytics > Miscellaneous as laid out in
    ``NAV_SECTIONS``) and each entry is
    rendered exactly once: if the same page were listed under several roles,
    the first (highest-priority) section wins.
    """
    allowed = allowed_module_keys(user)
    seen: set = set()
    sections = []
    for section in NAV_SECTIONS:
        entries = []
        for entry in section["entries"]:
            key = entry["key"]
            if key not in allowed or entry.get("api_only", False) or key in seen:
                continue
            seen.add(key)
            entries.append(ENTRY_BY_KEY[key])
        if entries:
            item = dict(section)
            item["entries"] = entries
            sections.append(item)
    return sections


def _display_name(user) -> str:
    get_full_name = getattr(user, "get_full_name", None)
    if callable(get_full_name):
        name = get_full_name()
        if name:
            return name
    return getattr(user, "username", "") or "User"


def _forbidden_context(request, entry) -> dict:
    user = request.user
    role = user_role(user)
    return {
        "page_title": "Access denied - CR Process Automation",
        "selected_option": entry["key"],
        "selected_regions": [],
        "user_name": _display_name(user),
        "user_role": role or ROLE_EXECUTOR,
        "running_tasks": [],
        "task_logs": [],
        "tasks": [],
        "menu_items": menu_items_for_user(user),
        "menu_sections": nav_sections_for_user(user),
        "module_label": entry["label"],
        "required_role": entry["min_role"],
    }


def module_access(key):
    """Gate a page-render view by module key in ``NAV_SECTIONS``.

    Anonymous visitors are sent to the login page (``login_required`` semantics,
    preserving ``?next=``). Authenticated users lacking the required role or
    ``is_staff`` (for ``staff_only`` entries) get a friendly 403 page.
    ``is_superuser`` does not bypass the hierarchy.
    """
    entry = ENTRY_BY_KEY.get(key)
    if entry is None:
        raise ValueError(f"Unknown module key: {key!r}")

    def decorator(view_func):
        @wraps(view_func)
        def wrapper(request, *args, **kwargs):
            user = getattr(request, "user", None)
            if user is None or not getattr(user, "is_authenticated", False):
                return redirect_to_login(
                    request.get_full_path(), login_url="login"
                )
            if not _entry_allowed(user, entry):
                content = render_to_string(
                    "dashboard/403.html",
                    _forbidden_context(request, entry),
                    request=request,
                )
                return HttpResponseForbidden(content)
            return view_func(request, *args, **kwargs)

        wrapper.module_access_key = key
        return wrapper

    return decorator


def module_access_json(key):
    """JSON counterpart of ``module_access`` for module-owned API endpoints.

    Pair with ``@login_required`` outside this decorator on API views so
    anonymous callers keep the standard login redirect. Disallowed users get
    a 403 ``JsonResponse`` with ``{"error": "forbidden", "required_role": ...}``.
    ``staff_only`` entries additionally require ``user.is_staff``.
    """
    entry = ENTRY_BY_KEY.get(key)
    if entry is None:
        raise ValueError(f"Unknown module key: {key!r}")

    def decorator(view_func):
        @wraps(view_func)
        def wrapper(request, *args, **kwargs):
            user = getattr(request, "user", None)
            if user is None or not getattr(user, "is_authenticated", False):
                return redirect_to_login(
                    request.get_full_path(), login_url="login"
                )
            if not _entry_allowed(user, entry):
                return JsonResponse(
                    {
                        "error": "forbidden",
                        "required_role": entry["min_role"],
                    },
                    status=403,
                )
            return view_func(request, *args, **kwargs)

        wrapper.module_access_json_key = key
        return wrapper

    return decorator
