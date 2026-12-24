"""Tests for the hardened security settings and response headers."""

from django.conf import settings
from django.test import Client, SimpleTestCase


class SecuritySettingsTests(SimpleTestCase):
    def test_basic_security_headers_configured(self):
        self.assertTrue(settings.SECURE_CONTENT_TYPE_NOSNIFF)
        self.assertEqual(settings.SECURE_REFERRER_POLICY, "same-origin")
        self.assertEqual(settings.X_FRAME_OPTIONS, "SAMEORIGIN")

    def test_csp_enabled_with_restrictive_directives(self):
        self.assertIn(
            "django.middleware.csp.ContentSecurityPolicyMiddleware",
            settings.MIDDLEWARE,
        )
        csp = settings.SECURE_CSP
        self.assertEqual(csp["object-src"], ["'none'"])
        self.assertEqual(csp["frame-ancestors"], ["'self'"])
        self.assertEqual(csp["base-uri"], ["'self'"])
        self.assertEqual(csp["form-action"], ["'self'"])
        self.assertIn("ws:", csp["connect-src"])
        self.assertIn("http://127.0.0.1:8765", csp["connect-src"])

    def test_csp_middleware_runs_right_after_security_middleware(self):
        middleware = settings.MIDDLEWARE
        index = middleware.index(
            "django.middleware.csp.ContentSecurityPolicyMiddleware"
        )
        self.assertEqual(
            middleware[index - 1], "django.middleware.security.SecurityMiddleware"
        )

    def test_csrf_cookie_stays_readable_by_javascript(self):
        # The page JS reads the csrftoken cookie for AJAX calls; making it
        # HttpOnly would silently break every fetch POST.
        self.assertFalse(getattr(settings, "CSRF_COOKIE_HTTPONLY", False))
        self.assertTrue(settings.SESSION_COOKIE_HTTPONLY)
        self.assertEqual(settings.SESSION_COOKIE_SAMESITE, "Lax")

    def test_upload_limits_exceed_django_defaults(self):
        self.assertGreater(settings.DATA_UPLOAD_MAX_MEMORY_SIZE, 2.5 * 1024 * 1024)
        # 20 attachments + 20 inline images are allowed by the mail API.
        self.assertGreaterEqual(settings.DATA_UPLOAD_MAX_NUMBER_FILES, 40)

    def test_hsts_and_ssl_redirect_are_opt_in(self):
        # Defaults must stay off for plain-HTTP intranet deployments.
        self.assertEqual(settings.SECURE_HSTS_SECONDS, 0)
        self.assertFalse(getattr(settings, "SECURE_SSL_REDIRECT", False))


class SecurityHeaderResponseTests(SimpleTestCase):
    def test_login_response_carries_security_headers(self):
        response = Client().get("/login/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Content-Security-Policy", response.headers)
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response.headers["Referrer-Policy"], "same-origin")
        policy = response.headers["Content-Security-Policy"]
        self.assertIn("object-src 'none'", policy)
        self.assertIn("frame-ancestors 'self'", policy)
