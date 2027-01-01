"""Tests for the linear role hierarchy, navigation registry and access gates."""

import copy
import json
from contextlib import ExitStack, suppress
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import AnonymousUser
from django.http import HttpResponse, HttpResponseForbidden
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.urls import Resolver404, resolve, reverse

from dashboard import access
from dashboard.templatetags.nav_filters import sidebar_sections

ALL_SECTION_LABELS = [
    "Administration",
    "Validator Tasks",
    "Team Management",
    "Night-SPOC Tasks",
    "Mail",
    "Executor Tasks",
    "Analytics",
    "Miscellaneous",
]

# Independent expectation table for all 23 NAV_SECTIONS entries.
EXPECTED_MIN_ROLE_BY_KEY = {
    "admin_dashboard": "Admin",
    "cr_planning": "Validator",
    "team_availability": "Validator",
    "team_availability_analysis": "Validator",
    "mail_center": "Validator",
    "mail_id_database": "Validator",
    "night_spoc": "Night-SPOC",
    "cr_wise_status": "Validator",
    "cr_history": "Validator",
    "region_crs": "Validator",
    "niam_template_db": "Validator",
    "niam_credentials": "Validator",
    "night_execution": "Executor",
    "cr_execution": "Executor",
    "itsm_tasks": "Executor",
    "niam_ticket_status": "Executor",
    "dashboard": "Night-SPOC",
    "vendor_wise_analysis": "Night-SPOC",
    "cr_success_rate_analysis": "Night-SPOC",
    "team_performance_analysis": "Night-SPOC",
    "automation_cr_analysis": "Night-SPOC",
    "change_password": "Executor",
    "contact_us": "Executor",
    "mail_bridge": "Executor",
}

# Module key -> canonical page path (all routes without path parameters).
GATED_PAGE_PATHS = {
    "cr_planning": "/planning/",
    "night_spoc": "/night-spoc/",
    "region_crs": "/region-crs/",
    "cr_history": "/cr_history/",
    "cr_wise_status": "/cr_wise_status/",
    "night_execution": "/night-execution/",
    "cr_execution": "/execution/",
    "itsm_tasks": "/itsm-tasks/",
    "niam_ticket_status": "/niam-ticket-status/",
    "dashboard": "/dashboard/",
    "vendor_wise_analysis": "/vendor-wise-analysis/",
    "cr_success_rate_analysis": "/cr-success-rate-analysis/",
    "team_performance_analysis": "/team-performance-analysis/",
    "automation_cr_analysis": "/automation-cr-analysis/",
    "niam_template_db": "/niam-template-db/",
    "niam_credentials": "/niam-credentials/",
    "change_password": "/change-password/",
    "contact_us": "/contact-us/",
    "mail_bridge": "/mail-bridge/",
}

# (label, http_method, path, min_role, staff_required)
# Minimum roles verified against template/JS callers:
# - filter-region-crs: only home.html (CR Planning, Validator).
# - fetch_user_options: only region_crs.html (Region CRs, Night-SPOC).
# - region_selection: home.html (CR Planning) and region_crs.html (Region CRs) -> Night-SPOC.
# - region-locks/*: region_locks.js shared lock UI for CR Planning / Region CRs / NIAM
#   region management (Night-SPOC+ pages).
GATED_API_CASES = [
    ("fetch_cr_wise_status", "get", "/fetch-cr-wise-status/", "Validator", False),
    ("fetch_region_cr_details_rc", "get", "/region-crs/fetch-region-cr-details/", "Validator", False),
    ("fetch_region_cr_details_hist", "get", "/cr_history/fetch-region-cr-details/", "Validator", False),
    ("save_region_cr_details", "post", "/region-crs/save-region-cr-details", "Validator", False),
    ("fetch_cr_history", "get", "/fetch-cr-history/", "Validator", False),
    ("download_cr_history", "get", "/download-cr-history/", "Validator", False),
    ("filter_region_crs", "get", "/filter-region-crs/", "Validator", False),
    ("fetch_niam_template_data", "get", "/fetch-niam-template-data/", "Validator", False),
    ("download_niam_template", "get", "/download-niam-template/", "Validator", False),
    ("start_niam_fetch_crs", "post", "/api/niam/fetch-crs/", "Validator", False),
    ("start_niam_ticket_generation", "post", "/api/niam/generate-ticket/", "Validator", False),
    ("save_niam_template_changes", "post", "/api/niam/save-changes/", "Validator", False),
    ("fetch_vendor_wise_analysis", "get", "/fetch-vendor-wise-analysis/", "Night-SPOC", False),
    ("fetch_cr_success_rate_analysis", "get", "/fetch-cr-success-rate-analysis/", "Night-SPOC", False),
    ("fetch_team_performance_analysis", "get", "/fetch-team-performance-analysis/", "Night-SPOC", False),
    ("fetch_automation_cr_analysis", "get", "/fetch-automation-cr-analysis/", "Night-SPOC", False),
    ("acquire_region_locks", "post", "/api/region-locks/acquire/", "Night-SPOC", False),
    ("release_region_locks", "post", "/api/region-locks/release/", "Night-SPOC", False),
    ("region_lock_status", "get", "/api/region-locks/status/", "Night-SPOC", False),
    ("region_selection", "get", "/api/region-selection/", "Night-SPOC", False),
    ("fetch_user_options", "get", "/fetch-user-options/", "Validator", False),
    ("admin_dashboard_data", "get", "/api/admin/dashboard-data/", "Admin", True),
    ("admin_user_logs", "get", "/api/admin/user-logs/", "Admin", True),
]


def make_user(role=None, staff=False, superuser=False):
    return SimpleNamespace(
        id=4242,
        username="role-tester",
        email="role-tester@example.com",
        is_authenticated=True,
        is_staff=staff,
        is_superuser=superuser,
        role=role,
        get_full_name=lambda: "Role Tester",
    )


def safe_common_context(request):
    user = request.user
    role = access.user_role(user)
    selected_option = ""
    with suppress(Resolver404):
        selected_option = resolve(request.path_info).url_name or ""
    return {
        "page_title": "CR Process Automation",
        "selected_option": selected_option,
        "user_name": "Role Tester",
        "user_role": role or access.ROLE_EXECUTOR,
        "running_tasks": [],
        "task_logs": [],
        "tasks": [],
        "selected_regions": [],
        "menu_items": access.menu_items_for_user(user),
        "menu_sections": access.nav_sections_for_user(user),
    }


def common_context_patchers():
    snapshot = {
        "night": "", "total_crs": 0, "regions": [], "users_by_role": [],
        "users": [], "recent_runs": [],
    }
    return [
        patch("dashboard.views._common_context", side_effect=safe_common_context),
        patch("dashboard.Region_CRs.views._common_context", side_effect=safe_common_context),
        patch("dashboard.CR_Wise_Status.views._common_context", side_effect=safe_common_context),
        patch("dashboard.CR_Wise_Status.views._cr_wise_status_columns", return_value=[]),
        patch("dashboard.views._niam_template_columns", return_value=[]),
        patch("dashboard.views._niam_dropdown_config", return_value={}),
        patch("dashboard.views._admin_dashboard_snapshot", return_value=snapshot),
    ]


def has_json_gate(view_func):
    current = view_func
    seen = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if hasattr(current, "module_access_json_key"):
            return True
        current = getattr(current, "__wrapped__", None)
    return False


class RoleHierarchyTests(SimpleTestCase):
    def test_role_order_and_ranks(self):
        self.assertEqual(
            access.ROLE_ORDER,
            ("Executor", "Night-SPOC", "Validator", "Admin"),
        )
        self.assertEqual(access.role_rank("Executor"), 0)
        self.assertEqual(access.role_rank("Night-SPOC"), 1)
        self.assertEqual(access.role_rank("Validator"), 2)
        self.assertEqual(access.role_rank("Admin"), 3)

    def test_role_at_least_matrix(self):
        roles = ["Executor", "Night-SPOC", "Validator", "Admin"]
        for user_index, user_role in enumerate(roles):
            for min_index, min_role in enumerate(roles):
                with self.subTest(user=user_role, minimum=min_role):
                    self.assertEqual(
                        access.role_at_least(user_role, min_role),
                        user_index >= min_index,
                    )

    def test_unknown_or_blank_role_is_executor_rank(self):
        for value in ("", "   ", None, "SuperAdmin", "manager", 0):
            with self.subTest(role=value):
                self.assertEqual(
                    access.role_rank(value), access.role_rank("Executor")
                )
                self.assertFalse(access.role_at_least(value, "Night-SPOC"))
                self.assertTrue(access.role_at_least(value, "Executor"))
                self.assertEqual(
                    access.allowed_module_keys(make_user(value)),
                    access.allowed_module_keys(make_user("Executor")),
                )

    def test_allowed_modules_form_supersets(self):
        ordered = ["Executor", "Night-SPOC", "Validator", "Admin"]
        for staff in (False, True):
            for high in ordered:
                for low in ordered:
                    if not access.role_at_least(high, low):
                        continue
                    with self.subTest(high=high, low=low, staff=staff):
                        high_keys = access.allowed_module_keys(
                            make_user(high, staff=staff)
                        )
                        low_keys = access.allowed_module_keys(
                            make_user(low, staff=staff)
                        )
                        self.assertTrue(low_keys.issubset(high_keys))


class RegistryValidationTests(SimpleTestCase):
    def test_hardcoded_min_roles_match_registry_for_all_19_entries(self):
        self.assertEqual(len(EXPECTED_MIN_ROLE_BY_KEY), 24)
        self.assertEqual(
            set(EXPECTED_MIN_ROLE_BY_KEY), set(access.ENTRY_BY_KEY)
        )
        self.assertNotIn("team_calendar", access.ENTRY_BY_KEY)
        for key, min_role in EXPECTED_MIN_ROLE_BY_KEY.items():
            with self.subTest(key=key):
                self.assertEqual(access.required_role_for(key), min_role)
                self.assertEqual(access.ENTRY_BY_KEY[key]["min_role"], min_role)
                self.assertEqual(access.section_for_key(key)["min_role"], min_role)

    def test_every_nav_entry_has_a_unique_icon_key(self):
        entries = [
            entry
            for section in access.NAV_SECTIONS
            for entry in section["entries"]
        ]
        self.assertEqual(
            len(entries), sum(len(s["entries"]) for s in access.NAV_SECTIONS)
        )
        icons = [entry.get("icon") for entry in entries]
        for icon in icons:
            self.assertIsInstance(icon, str)
            self.assertTrue(icon)
        self.assertEqual(len(set(icons)), len(icons))

    def test_current_registry_passes_import_validation(self):
        access._validate_registry_roles()

    def test_invalid_section_min_role_raises_value_error(self):
        bad_sections = copy.deepcopy(list(access.NAV_SECTIONS))
        bad_sections[1]["min_role"] = "SuperValidator"
        with patch.object(access, "NAV_SECTIONS", tuple(bad_sections)):
            with self.assertRaises(ValueError):
                access._validate_registry_roles()

    def test_role_constant_missing_from_role_order_raises_value_error(self):
        bad_order = ("Executor", "Night-SPOC", "Validator")
        with patch.object(access, "ROLE_ORDER", bad_order):
            with self.assertRaises(ValueError):
                access._validate_registry_roles()
        with patch.object(access, "ROLE_ADMIN", "Root"):
            with self.assertRaises(ValueError):
                access._validate_registry_roles()

    def test_role_rank_keeps_executor_fallback_for_user_roles_only(self):
        self.assertEqual(access.role_rank("Root"), access.role_rank("Executor"))
        self.assertEqual(access.role_rank(""), access.role_rank("Executor"))


class NavSectionsTests(SimpleTestCase):
    def _section_labels(self, user):
        return [s["label"] for s in access.nav_sections_for_user(user)]

    def test_admin_sees_all_sections(self):
        self.assertEqual(
            self._section_labels(make_user("Admin", staff=True)),
            ALL_SECTION_LABELS,
        )

    def test_non_staff_admin_excludes_staff_only_section(self):
        user = make_user("Admin", staff=False)
        self.assertEqual(
            self._section_labels(user),
            [label for label in ALL_SECTION_LABELS if label != "Administration"],
        )
        self.assertNotIn("admin_dashboard", access.allowed_module_keys(user))

    def test_validator_sees_validator_and_below_sections(self):
        self.assertEqual(
            self._section_labels(make_user("Validator")),
            [
                "Validator Tasks",
                "Team Management",
                "Night-SPOC Tasks",
                "Mail",
                "Executor Tasks",
                "Analytics",
                "Miscellaneous",
            ],
        )

    def test_night_spoc_sees_night_and_below_sections(self):
        self.assertEqual(
            self._section_labels(make_user("Night-SPOC")),
            [
                "Night-SPOC Tasks",
                "Executor Tasks",
                "Analytics",
                "Miscellaneous",
            ],
        )

    def test_executor_sees_executor_and_misc_only(self):
        self.assertEqual(
            self._section_labels(make_user("Executor")),
            ["Executor Tasks", "Miscellaneous"],
        )

    def test_nav_sections_contain_only_allowed_entries_and_non_empty(self):
        for role in access.ROLE_ORDER:
            user = make_user(role, staff=True)
            allowed = access.allowed_module_keys(user)
            sections = access.nav_sections_for_user(user)
            self.assertTrue(sections)
            for section in sections:
                self.assertTrue(section["entries"])
                self.assertTrue(
                    access.role_at_least(user.role, section["min_role"])
                )
                for entry in section["entries"]:
                    self.assertIn(entry["key"], allowed)
                    self.assertIsInstance(entry["in_menu"], bool)
                    self.assertIsInstance(entry["staff_only"], bool)

    def test_backward_compatible_flat_helpers(self):
        staff_admin = make_user("Admin", staff=True)
        modules = access.modules_for_user(staff_admin)
        # api_only entries stay allowed for module_access but are not navigable.
        navigable = {
            key
            for key in access.allowed_module_keys(staff_admin)
            if not access.ENTRY_BY_KEY[key].get("api_only")
        }
        self.assertEqual({m["key"] for m in modules}, navigable)
        self.assertIn("mail_center", access.allowed_module_keys(staff_admin))
        self.assertNotIn("mail_center", {m["key"] for m in modules})
        self.assertIn("change_password", {m["key"] for m in modules})

        menu_items = access.menu_items_for_user(staff_admin)
        menu_keys = {item["key"] for item in menu_items}
        self.assertIn("cr_planning", menu_keys)
        self.assertIn("contact_us", menu_keys)
        self.assertNotIn("change_password", menu_keys)
        self.assertNotIn("admin_dashboard", menu_keys)
        for item in menu_items:
            self.assertEqual(set(item), {"key", "label", "url_name"})

    def test_entry_lookup_helpers(self):
        self.assertEqual(
            len(access.ENTRY_BY_KEY),
            sum(len(s["entries"]) for s in access.NAV_SECTIONS),
        )
        self.assertEqual(access.required_role_for("cr_planning"), "Validator")
        self.assertEqual(access.required_role_for("night_execution"), "Executor")
        self.assertEqual(access.required_role_for("night_spoc"), "Night-SPOC")
        self.assertEqual(access.required_role_for("admin_dashboard"), "Admin")
        self.assertEqual(
            access.section_for_key("cr_planning")["key"], "validator_tasks"
        )
        self.assertIsNone(access.section_for_key("not_a_module"))

    def test_sidebar_filter_drops_non_menu_entries(self):
        user = make_user("Admin", staff=True)
        sections = sidebar_sections(access.nav_sections_for_user(user))
        by_label = {s["label"]: s for s in sections}
        self.assertNotIn("Administration", by_label)
        misc_keys = {e["key"] for e in by_label["Miscellaneous"]["entries"]}
        self.assertEqual(misc_keys, {"mail_bridge", "contact_us"})
        self.assertNotIn("change_password", misc_keys)

    def test_every_registry_url_name_resolves(self):
        for section in access.NAV_SECTIONS:
            for entry in section["entries"]:
                if entry.get("api_only") or not entry.get("url_name"):
                    continue
                with self.subTest(url_name=entry["url_name"]):
                    url = reverse(entry["url_name"])
                    self.assertTrue(url.startswith("/"))
                    match = resolve(url)
                    self.assertEqual(match.url_name, entry["url_name"])

    def test_new_scaffold_routes(self):
        self.assertEqual(reverse("cr_execution"), "/execution/")
        self.assertEqual(reverse("itsm_tasks"), "/itsm-tasks/")
        self.assertEqual(reverse("niam_ticket_status"), "/niam-ticket-status/")
        self.assertEqual(reverse("night_spoc"), "/night-spoc/")


class ModuleAccessDecoratorTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self._planning_stub = access.module_access("cr_planning")(
            lambda request: HttpResponse("ok")
        )
        self._admin_stub = access.module_access("admin_dashboard")(
            lambda request: HttpResponse("admin ok")
        )
        self._admin_json_stub = access.module_access_json("admin_dashboard")(
            lambda request: HttpResponse('{"ok": true}', content_type="application/json")
        )

    def _call(self, func, role=None, staff=False, authenticated=True):
        request = self.factory.get("/test-path/")
        if authenticated:
            request.user = make_user(role, staff=staff)
        else:
            request.user = AnonymousUser()
        request.session = {"selected_regions": []}
        return func(request)

    def test_unauthenticated_redirects_to_login(self):
        response = self._call(self._planning_stub, authenticated=False)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith("/login/"))
        self.assertIn("next=", response["Location"])

    def test_disallowed_role_returns_friendly_403(self):
        response = self._call(self._planning_stub, role="Executor")
        self.assertIsInstance(response, HttpResponseForbidden)
        self.assertEqual(response.status_code, 403)
        self.assertContains(response, "Access denied", status_code=403)
        self.assertContains(response, 'href="/home/"', status_code=403)

    def test_allowed_role_passes_through(self):
        response = self._call(self._planning_stub, role="Validator")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"ok")

    def test_staff_only_also_requires_is_staff(self):
        for staff, expected in ((False, 403), (True, 200)):
            response = self._call(self._admin_stub, role="Admin", staff=staff)
            self.assertEqual(response.status_code, expected)
        response = self._call(self._admin_stub, role="Executor", staff=True)
        self.assertEqual(response.status_code, 403)

    def test_is_superuser_does_not_bypass_hierarchy(self):
        request = self.factory.get("/planning/")
        request.user = make_user("Executor", staff=True, superuser=True)
        request.session = {"selected_regions": []}
        self.assertEqual(self._planning_stub(request).status_code, 403)

    def test_module_access_json_shapes(self):
        denied = self._call(
            self._admin_json_stub, role="Admin", staff=False
        )
        self.assertEqual(denied.status_code, 403)
        self.assertTrue(denied["Content-Type"].startswith("application/json"))
        self.assertEqual(
            json.loads(denied.content),
            {"error": "forbidden", "required_role": "Admin"},
        )

        non_admin_staff = self._call(
            self._admin_json_stub, role="Night-SPOC", staff=True
        )
        self.assertEqual(non_admin_staff.status_code, 403)

        allowed = self._call(
            self._admin_json_stub, role="Admin", staff=True
        )
        self.assertEqual(allowed.status_code, 200)

        anon = self._call(self._admin_json_stub, authenticated=False)
        self.assertEqual(anon.status_code, 302)

    def test_unknown_module_key_rejected_at_decoration(self):
        for factory in (access.module_access, access.module_access_json):
            with self.assertRaises(ValueError):
                factory("does_not_exist")(lambda request: None)


class PageUrlAccessTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def _call(self, path, user):
        request = self.factory.get(path)
        request.user = user
        request.session = {"selected_regions": []}
        with ExitStack() as stack:
            for patcher in common_context_patchers():
                stack.enter_context(patcher)
            return resolve(path).func(request)

    def test_registry_paths_match_reverse(self):
        self.assertEqual(len(GATED_PAGE_PATHS), 19)
        for key, path in GATED_PAGE_PATHS.items():
            with self.subTest(key=key):
                url_name = access.ENTRY_BY_KEY[key]["url_name"]
                self.assertEqual(reverse(url_name), path)

    def test_full_page_matrix_across_roles_and_staff_flags(self):
        roles = ("Executor", "Night-SPOC", "Validator", "Admin")
        for role in roles:
            for staff in (False, True):
                user = make_user(role, staff=staff)
                for key, path in GATED_PAGE_PATHS.items():
                    expected = (
                        200
                        if access.role_at_least(
                            role, EXPECTED_MIN_ROLE_BY_KEY[key]
                        )
                        else 403
                    )
                    with self.subTest(url=path, role=role, staff=staff):
                        self.assertEqual(
                            self._call(path, user).status_code, expected
                        )

                # /admin/ requires role Admin AND is_staff; otherwise 302 home.
                with self.subTest(url="/admin/", role=role, staff=staff):
                    admin_resp = self._call("/admin/", user)
                    if role == "Admin" and staff:
                        self.assertEqual(admin_resp.status_code, 200)
                    else:
                        self.assertEqual(admin_resp.status_code, 302)
                        self.assertEqual(
                            admin_resp["Location"], reverse("home")
                        )

    def test_planning_spot_checks(self):
        executor_resp = self._call("/planning/", make_user("Executor"))
        self.assertEqual(executor_resp.status_code, 403)
        self.assertContains(executor_resp, "Access denied", status_code=403)
        self.assertContains(executor_resp, 'href="/home/"', status_code=403)

        validator_resp = self._call("/planning/", make_user("Validator"))
        self.assertEqual(validator_resp.status_code, 200)

    def test_anonymous_users_redirect_to_login_on_gated_pages(self):
        for key, path in GATED_PAGE_PATHS.items():
            with self.subTest(url=path):
                response = self._call(path, AnonymousUser())
                self.assertEqual(response.status_code, 302)
                self.assertTrue(response["Location"].startswith("/login/"))
                self.assertIn("next=", response["Location"])

    def test_unknown_role_treated_as_executor_for_urls(self):
        for bad_role in ("Wizard", "", None):
            with self.subTest(role=bad_role):
                for path in ("/night-execution/", "/execution/", "/itsm-tasks/", "/contact-us/"):
                    self.assertEqual(
                        self._call(path, make_user(bad_role)).status_code, 200
                    )
                for path in ("/planning/", "/night-spoc/", "/cr_history/", "/region-crs/", "/dashboard/"):
                    self.assertEqual(
                        self._call(path, make_user(bad_role)).status_code, 403
                    )

    def test_home_is_ungated_for_authenticated_users(self):
        for role in ("Admin", "Validator", "Night-SPOC", "Executor", "Unknown"):
            with self.subTest(role=role):
                user = make_user(role, staff=(role == "Admin"))
                self.assertEqual(self._call("/home/", user).status_code, 200)

    def test_shared_lifecycle_and_self_service_endpoints_not_module_gated(self):
        from dashboard.Night_Execution import views as night_views
        from dashboard import views

        shared_views = (
            views.start_task,
            views.task_dashboard_data,
            views.submit_otp,
            views.submit_password,
            views.acknowledge_alert,
            views.download_task_output,
            views.check_replica_sync_status,
            views.update_niam_credentials,
            views.update_password,
            views.health_check,
            views.login_view,
            views.logout_view,
            night_views.fetch_night_execution_crs,
            night_views.start_night_execution_task,
        )
        for view in shared_views:
            with self.subTest(view=view.__name__):
                self.assertIsNone(getattr(view, "module_access_key", None))
                self.assertIsNone(getattr(view, "module_access_json_key", None))


class ApiGateTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def _request(self, method, path, role, staff, query=""):
        user = make_user(role, staff=staff)
        full_path = path + query
        if method == "get":
            request = self.factory.get(full_path)
        else:
            request = self.factory.post(
                full_path, data="{}", content_type="application/json"
            )
        request.user = user
        request.session = {"selected_regions": ["north"]}
        return request

    def _empty_qs(self):
        m = MagicMock()
        for chain_method in (
            "using", "select_related", "filter", "exclude", "order_by",
            "annotate", "prefetch_related",
        ):
            getattr(m, chain_method).return_value = m
        m.values.return_value = m
        m.values_list.return_value = m
        m.count.return_value = 0
        m.first.return_value = None
        m.exists.return_value = False
        m.aggregate.return_value = {}
        m.delete.return_value = (0, {})
        m.update.return_value = 0
        m.__iter__.return_value = iter([])
        m.__getitem__.side_effect = (
            lambda key: [] if isinstance(key, slice) else None
        )
        return m

    def _downstream_patches(self, path):
        """Mocks that let minimum-role requests reach the view body DB-free."""
        from datetime import date

        from dashboard import models, views
        from dashboard.Region_CRs import views as region_views

        patches = [
            patch("dashboard.views._admin_dashboard_snapshot", return_value={}),
            patch("dashboard.views._read_user_log", return_value=([], "test")),
            patch("dashboard.views._niam_period_query", return_value=[]),
            patch("dashboard.views._niam_dropdown_config", return_value={"options": {}}),
            patch("dashboard.views._niam_template_columns", return_value=[]),
            patch.object(region_views, "_get_cr_history_queryset", return_value=(
                self._empty_qs(), date(2026, 12, 1), date(2026, 12, 1), None
            )),
            patch.object(region_views, "_user_can_edit_region_crs", return_value=True),
            patch("dashboard.views._locked_by_others", return_value=[]),
        ]
        for model in (
            models.MasterCRDatabase,
            models.CRWiseStatus,
            models.SelectedDateTable,
            models.UserManagement,
            models.RegionLock,
            models.TaskRun,
        ):
            patches.append(patch.object(model, "objects", self._empty_qs()))
        return patches

    def test_all_expected_endpoints_carry_json_gate(self):
        for label, method, path, min_role, staff_only in GATED_API_CASES:
            with self.subTest(endpoint=label, path=path):
                resolved = resolve(path)
                self.assertTrue(has_json_gate(resolved.func))

    def test_below_minimum_roles_get_403_json(self):
        roles = ("Executor", "Night-SPOC", "Validator", "Admin")
        for label, method, path, min_role, staff_only in GATED_API_CASES:
            for role in roles:
                for staff in (False, True):
                    below_rank = access.role_rank(role) < access.role_rank(min_role)
                    missing_staff = staff_only and not staff
                    if not (below_rank or missing_staff):
                        continue
                    with self.subTest(endpoint=label, role=role, staff=staff):
                        query = "?date=2026-12-01&regions=north" if method == "get" else ""
                        request = self._request(
                            method, path, role, staff, query=query
                        )
                        response = resolve(path).func(request)
                        self.assertEqual(response.status_code, 403)
                        self.assertTrue(
                            response["Content-Type"].startswith("application/json")
                        )
                        self.assertEqual(
                            json.loads(response.content),
                            {"error": "forbidden", "required_role": min_role},
                        )

    def test_minimum_role_is_not_forbidden(self):
        for label, method, path, min_role, staff_only in GATED_API_CASES:
            staff = staff_only
            if path == "/api/admin/user-logs/":
                query = "?username=karan"
            elif method == "get":
                query = "?date=2026-12-01&regions=north"
            else:
                query = ""
            with self.subTest(endpoint=label, min_role=min_role, staff=staff):
                request = self._request(method, path, min_role, staff, query=query)
                with ExitStack() as stack:
                    for patcher in self._downstream_patches(path):
                        stack.enter_context(patcher)
                    response = resolve(path).func(request)
                    status_code = response.status_code
                    if hasattr(response, "streaming_content"):
                        response.close()
                    else:
                        body_snippet = response.content[:120]
                        response.close()
                        self.assertNotEqual(
                            status_code, 403,
                            f"{label}: minimum role {min_role} (staff={staff}) got 403: {body_snippet!r}",
                        )
                        continue
                    self.assertNotEqual(
                        status_code, 403,
                        f"{label}: minimum role {min_role} (staff={staff}) got {status_code}",
                    )


class RealClientContextTests(TestCase):
    """Exercise one real _common_context and middleware stack via test Client."""

    def test_executor_contact_us_and_planning_via_client(self):
        from dashboard.models import UserManagement

        user = UserManagement.objects.create_user(
            username="exec-client",
            email="exec-client@example.com",
            password="Client#12345",
            role="Executor",
        )
        self.client.force_login(user)

        contact = self.client.get("/contact-us/")
        self.assertEqual(contact.status_code, 200)
        self.assertContains(contact, "Enjoy Maity")
        self.assertIn("menu_sections", contact.context)

        planning = self.client.get("/planning/")
        self.assertEqual(planning.status_code, 403)
        self.assertContains(planning, "Access denied", status_code=403)


class NavigationRenderingTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def _get(self, path, user):
        request = self.factory.get(path)
        request.user = user
        request.session = {"selected_regions": []}
        with ExitStack() as stack:
            for patcher in common_context_patchers():
                stack.enter_context(patcher)
            return resolve(path).func(request)

    def test_home_renders_section_headings_per_role(self):
        expected = {
            "Admin": ALL_SECTION_LABELS,
            "Validator": [
                "Validator Tasks",
                "Team Management",
                "Night-SPOC Tasks",
                "Mail",
                "Executor Tasks",
                "Analytics",
                "Miscellaneous",
            ],
            "Night-SPOC": [
                "Night-SPOC Tasks",
                "Executor Tasks",
                "Analytics",
                "Miscellaneous",
            ],
            "Executor": ["Executor Tasks", "Miscellaneous"],
        }
        for role, visible in expected.items():
            staff = role == "Admin"
            response = self._get("/home/", make_user(role, staff=staff))
            self.assertEqual(response.status_code, 200)
            content = response.content.decode()
            self.assertIn('class="home-role-chip"', content)
            self.assertIn(role, content)
            for label in ALL_SECTION_LABELS:
                marker = f'>{label}</h3>'
                if label in visible:
                    self.assertIn(marker, content, f"{role} missing {label}")
                else:
                    self.assertNotIn(marker, content, f"{role} should hide {label}")

    def test_home_cards_link_to_allowed_modules(self):
        response = self._get("/home/", make_user("Executor"))
        self.assertContains(response, 'href="/night-execution/"')
        self.assertContains(response, 'href="/execution/"')
        self.assertContains(response, 'href="/itsm-tasks/"')
        self.assertContains(response, 'href="/niam-ticket-status/"')
        self.assertContains(response, 'href="/contact-us/"')
        self.assertNotContains(response, 'href="/planning/"')
        self.assertNotContains(response, 'href="/night-spoc/"')

    def test_sidebar_renders_groups_active_state_and_toggle(self):
        response = self._get("/planning/", make_user("Validator"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="sidebar-toggle"')
        self.assertContains(response, 'aria-expanded="true"')
        self.assertContains(response, "cr-sidebar-collapsed")
        self.assertContains(response, 'class="sidebar-section-title"')
        self.assertContains(response, "Validator Tasks")
        self.assertContains(response, "Miscellaneous")
        self.assertContains(
            response,
            '<a href="/planning/" class="option-btn active" aria-current="page">',
        )
        self.assertNotContains(response, 'href="/change-password/" class="option-btn')

    def test_scaffold_pages_render_expected_content(self):
        cases = (
            ("/execution/", "Executor", "CR Execution"),
            ("/itsm-tasks/", "Executor", "ITSM Tasks"),
            ("/niam-ticket-status/", "Executor", "NIAM Ticket Status"),
        )
        for path, role, heading in cases:
            with self.subTest(path=path):
                response = self._get(path, make_user(role))
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, heading)
                self.assertContains(response, "Coming soon")
        # Night-SPOC is a real dashboard now (CR board + NIAM tickets).
        spoc = self._get("/night-spoc/", make_user("Night-SPOC"))
        self.assertEqual(spoc.status_code, 200)
        self.assertContains(spoc, "Night-SPOC Dashboard")
        self.assertContains(spoc, "Planned CRs")
        self.assertContains(spoc, "NIAM Tickets")
        self.assertNotContains(spoc, "Coming soon")
