"""Admin site header: the Home shortcut is on every /admin/models/ page."""

from django.test import TestCase
from django.urls import reverse

from dashboard.models import UserManagement


class AdminSiteHeaderTests(TestCase):
    def setUp(self):
        self.admin = UserManagement.objects.create_user(
            username="site-admin",
            email="site-admin@example.com",
            password="Pass#12345",
            role="Admin",
            is_staff=True,
            is_superuser=True,
        )
        self.client.force_login(self.admin)

    def test_home_icon_links_to_app_home_on_admin_pages(self):
        for url in (
            reverse("admin:index"),
            reverse("admin:auth_group_changelist"),
        ):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                html = response.content.decode("utf-8")
                self.assertIn(f'href="{reverse("home")}"', html)
                self.assertIn('aria-label="Home"', html)
                # Left icon identifies the admin dashboard (grid icon).
                self.assertIn(f'href="{reverse("admin_dashboard")}"', html)
                self.assertIn('aria-label="Admin dashboard"', html)
                # The old "View site" eye icon is gone.
                self.assertNotIn("M2 12s3.5-7 10-7", html)
