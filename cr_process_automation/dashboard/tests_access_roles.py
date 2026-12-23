"""Tests for the linear role hierarchy, navigation registry and page gates."""

from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import AnonymousUser
from django.http import HttpResponse, HttpResponseForbidden
from django.test import RequestFactory, SimpleTestCase
from django.urls import resolve, reverse

from dashboard import access
from dashboard.templatetags.nav_filters import sidebar_sections

ALL_SECTION_LABELS = [
    "Administration",
    "Validator Tasks",
    "Night-SPOC Tasks",
    "Executor Tasks",
    "Analytics",
    "Miscellaneous",
]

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
}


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
    from contextlib import suppress
    from django.urls import Resolver404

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
                "Night-SPOC Tasks",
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
        self.assertEqual(
            {m["key"] for m in modules},
            access.allowed_module_keys(staff_admin),
        )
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
        self.assertEqual(misc_keys, {"contact_us"})
        self.assertNotIn("change_password", misc_keys)

    def test_every_registry_url_name_resolves(self):
        for section in access.NAV_SECTIONS:
            for entry in section["entries"]:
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

    def test_unauthenticated_redirects_to_login(self):
        request = self.factory.get("/planning/")
        request.user = AnonymousUser()
        response = self._planning_stub(request)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith("/login/"))
        self.assertIn("next=", response["Location"])

    def test_disallowed_role_returns_friendly_403(self):
        request = self.factory.get("/planning/")
        request.user = make_user("Executor")
        request.session = {"selected_regions": []}
        response = self._planning_stub(request)
        self.assertIsInstance(response, HttpResponseForbidden)
        self.assertEqual(response.status_code, 403)
        self.assertContains(response, "Access denied", status_code=403)
        self.assertContains(response, 'href="/home/"', status_code=403)

    def test_allowed_role_passes_through(self):
        request = self.factory.get("/planning/")
        request.user = make_user("Validator")
        response = self._planning_stub(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"ok")

    def test_staff_only_also_requires_is_staff(self):
        for staff, expected in ((False, 403), (True, 200)):
            request = self.factory.get("/admin/")
            request.user = make_user("Admin", staff=staff)
            request.session = {"selected_regions": []}
            response = self._admin_stub(request)
            self.assertEqual(response.status_code, expected)

        request = self.factory.get("/admin/")
        request.user = make_user("Executor", staff=True)
        request.session = {"selected_regions": []}
        self.assertEqual(self._admin_stub(request).status_code, 403)

    def test_is_superuser_does_not_bypass_hierarchy(self):
        request = self.factory.get("/planning/")
        request.user = make_user("Executor", staff=True, superuser=True)
        request.session = {"selected_regions": []}
        self.assertEqual(self._planning_stub(request).status_code, 403)

    def test_unknown_module_key_rejected_at_decoration(self):
        with self.assertRaises(ValueError):
            access.module_access("does_not_exist")(lambda request: None)


class PageUrlAccessTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def _request(self, path, user):
        request = self.factory.get(path)
        request.user = user
        request.session = {"selected_regions": []}
        return request

    def _patched_pages(self):
        return (
            patch("dashboard.views._common_context", side_effect=safe_common_context),
            patch(
                "dashboard.Region_CRs.views._common_context",
                side_effect=safe_common_context,
            ),
            patch(
                "dashboard.CR_Wise_Status.views._common_context",
                side_effect=safe_common_context,
            ),
            patch(
                "dashboard.CR_Wise_Status.views._cr_wise_status_columns",
                return_value=[],
            ),
            patch("dashboard.views._niam_template_columns", return_value=[]),
            patch("dashboard.views._niam_dropdown_config", return_value={}),
        )

    def _call(self, path, user):
        from contextlib import ExitStack

        request = self._request(path, user)
        with ExitStack() as stack:
            for patcher in self._patched_pages():
                stack.enter_context(patcher)
            return resolve(path).func(request)

    def test_registry_paths_match_reverse(self):
        self.assertEqual(len(GATED_PAGE_PATHS), 18)
        for key, path in GATED_PAGE_PATHS.items():
            with self.subTest(key=key):
                url_name = access.ENTRY_BY_KEY[key]["url_name"]
                self.assertEqual(reverse(url_name), path)

    def test_each_role_direct_url_access_matches_hierarchy(self):
        roles = [
            ("Executor", True),
            ("Night-SPOC", True),
            ("Validator", True),
            ("Admin", True),
        ]
        for key, path in GATED_PAGE_PATHS.items():
            for role, staff in roles:
                user = make_user(role, staff=staff)
                expected = (
                    200 if key in access.allowed_module_keys(user) else 403
                )
                with self.subTest(url=path, role=role, staff=staff):
                    response = self._call(path, user)
                    self.assertEqual(response.status_code, expected)

    def test_planning_spot_checks(self):
        executor_resp = self._call("/planning/", make_user("Executor"))
        self.assertEqual(executor_resp.status_code, 403)
        self.assertContains(executor_resp, "Access denied", status_code=403)
        self.assertContains(executor_resp, 'href="/home/"', status_code=403)

        validator_resp = self._call("/planning/", make_user("Validator"))
        self.assertEqual(validator_resp.status_code, 200)

    def test_non_staff_admin_forbidden_on_staff_only_page_by_decorator(self):
        request = self._request("/admin/", make_user("Admin", staff=False))
        response = resolve("/admin/").func(request)
        # admin_dashboard_view keeps its existing redirect-to-home behaviour.
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], reverse("home"))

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

    def test_api_endpoints_are_not_gated_by_module_access(self):
        from dashboard.CR_Wise_Status import views as crw_views
        from dashboard.Night_Execution import views as night_views
        from dashboard.Region_CRs import views as region_views
        from dashboard import views

        api_views = (
            views.fetch_vendor_wise_analysis,
            views.fetch_cr_success_rate_analysis,
            views.fetch_team_performance_analysis,
            views.fetch_automation_cr_analysis,
            views.fetch_niam_template_data,
            views.update_niam_credentials,
            views.update_password,
            views.task_dashboard_data,
            crw_views.fetch_cr_wise_status,
            night_views.fetch_night_execution_crs,
            night_views.start_night_execution_task,
            region_views.fetch_region_cr_details,
            region_views.fetch_cr_history,
            region_views.save_region_cr_details,
        )
        for view in api_views:
            with self.subTest(view=view.__name__):
                self.assertIsNone(getattr(view, "module_access_key", None))


class NavigationRenderingTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def _get(self, path, user):
        request = self.factory.get(path)
        request.user = user
        request.session = {"selected_regions": []}
        patches = (
            patch("dashboard.views._common_context", side_effect=safe_common_context),
            patch("dashboard.Region_CRs.views._common_context", side_effect=safe_common_context),
            patch("dashboard.CR_Wise_Status.views._common_context", side_effect=safe_common_context),
            patch("dashboard.CR_Wise_Status.views._cr_wise_status_columns", return_value=[]),
            patch("dashboard.views._niam_template_columns", return_value=[]),
            patch("dashboard.views._niam_dropdown_config", return_value={}),
        )
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
            return resolve(path).func(request)

    def test_home_renders_section_headings_per_role(self):
        expected = {
            "Admin": ALL_SECTION_LABELS,
            "Validator": [
                "Validator Tasks",
                "Night-SPOC Tasks",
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
        # change_password is in_menu=False and lives in the top bar, not the menu.
        self.assertNotContains(response, 'href="/change-password/" class="option-btn')

    def test_scaffold_pages_render_expected_content(self):
        cases = (
            ("/night-spoc/", "Night-SPOC", "Night-SPOC Dashboard"),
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
        spoc = self._get("/night-spoc/", make_user("Night-SPOC"))
        self.assertContains(spoc, 'class="scaffold-stat-card"')
