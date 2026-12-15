"""Role-based module access for the landing page and the sidebar.

One table drives both, so a role change only has to happen here:

* the intermediary home page shows the modules allowed for the signed-in role;
* the shared sidebar menu is filtered with the same list.

Unknown or blank roles deliberately keep every non-staff module available, so
legacy accounts are never locked out of pages they could already open.
"""

from __future__ import annotations

ROLE_ADMIN = "Admin"
ROLE_VALIDATOR = "Validator"
ROLE_NIGHT_SPOC = "Night-SPOC"
ROLE_EXECUTOR = "Executor"

KNOWN_ROLES = (ROLE_ADMIN, ROLE_VALIDATOR, ROLE_NIGHT_SPOC, ROLE_EXECUTOR)

_ALL_ROLES = set(KNOWN_ROLES)

# Ordered catalogue. ``roles`` is the set allowed to see the module; a
# ``staff_only`` module additionally requires ``user.is_staff``.
MODULES = (
    {
        "key": "cr_planning",
        "label": "CR Planning",
        "url_name": "cr_planning",
        "icon": "planning",
        "description": "Pick the night date and regions, then run the planning tasks.",
        "roles": {ROLE_ADMIN, ROLE_VALIDATOR, ROLE_NIGHT_SPOC},
    },
    {
        "key": "night_execution",
        "label": "Night Execution",
        "url_name": "night_execution",
        "icon": "execution",
        "description": "Work the CRs assigned to you during the night shift.",
        "roles": {ROLE_ADMIN, ROLE_NIGHT_SPOC, ROLE_EXECUTOR},
    },
    {
        "key": "night_spoc",
        "label": "Night-SPOC",
        "url_name": "night_spoc",
        "icon": "moon",
        "description": "Coordination view for the night shift.",
        "roles": {ROLE_ADMIN, ROLE_NIGHT_SPOC},
    },
    {
        "key": "region_crs",
        "label": "Region CRs",
        "url_name": "region_crs",
        "icon": "region",
        "description": "Review and edit CR rows region by region.",
        "roles": _ALL_ROLES,
    },
    {
        "key": "cr_wise_status",
        "label": "CR-Wise Status",
        "url_name": "cr_wise_status",
        "icon": "status",
        "description": "One row per CR with every task status.",
        "roles": _ALL_ROLES,
    },
    {
        "key": "cr_history",
        "label": "CR History",
        "url_name": "cr_history",
        "icon": "history",
        "description": "Search past nights and export the history sheet.",
        "roles": _ALL_ROLES,
    },
    {
        "key": "niam_template_db",
        "label": "NIAM Template Database",
        "url_name": "niam_template_db",
        "icon": "niam",
        "description": "Prepare, edit and raise NIAM tickets.",
        "roles": {ROLE_ADMIN, ROLE_VALIDATOR, ROLE_NIGHT_SPOC},
    },
    {
        "key": "niam_credentials",
        "label": "NIAM Credentials",
        "url_name": "niam_credentials",
        "icon": "key",
        "description": "Keep your NIAM OLM ID and password current.",
        "roles": _ALL_ROLES,
    },
    {
        "key": "change_password",
        "label": "Change Password",
        "url_name": "change_password",
        "icon": "lock",
        "description": "Update your application password.",
        "roles": _ALL_ROLES,
        "in_menu": False,
    },
    {
        "key": "contact_us",
        "label": "Contact Us",
        "url_name": "contact_us",
        "icon": "mail",
        "description": "Reach the PS-CORE automation team.",
        "roles": _ALL_ROLES,
    },
    {
        "key": "admin_dashboard",
        "label": "Admin Dashboard",
        "url_name": "admin_dashboard",
        "icon": "admin",
        "description": "Operations overview, region locks and user logs.",
        "roles": set(),
        "staff_only": True,
        "in_menu": False,
    },
)


def user_role(user) -> str:
    return str(getattr(user, "role", "") or "").strip()


def allowed_module_keys(user) -> set:
    """Keys of the modules *user* may open."""
    role = user_role(user)
    if role in KNOWN_ROLES:
        allowed = {module["key"] for module in MODULES if role in module["roles"]}
    else:
        # Unknown/blank role: keep the pages the account already could use.
        allowed = {
            module["key"] for module in MODULES if not module.get("staff_only")
        }

    if getattr(user, "is_staff", False):
        allowed |= {
            module["key"] for module in MODULES if module.get("staff_only")
        }
    return allowed


def modules_for_user(user) -> list:
    """Landing-page entries for *user*, in catalogue order."""
    allowed = allowed_module_keys(user)
    return [module for module in MODULES if module["key"] in allowed]


def menu_items_for_user(user) -> list:
    """Sidebar entries for *user* (same filter, menu-only modules skipped)."""
    return [
        {"key": module["key"], "label": module["label"], "url_name": module["url_name"]}
        for module in modules_for_user(user)
        if module.get("in_menu", True)
    ]
