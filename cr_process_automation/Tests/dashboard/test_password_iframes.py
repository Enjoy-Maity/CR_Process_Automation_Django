"""Show/hide toggle on the password-taking iframes."""

from django import forms
from django.template.loader import get_template
from django.test import SimpleTestCase


class PasswordForm(forms.Form):
    task_id = forms.CharField(widget=forms.HiddenInput, required=False)
    run_key = forms.CharField(widget=forms.HiddenInput, required=False)
    password = forms.CharField(
        widget=forms.PasswordInput(attrs={"class": "form-control"})
    )


class OtpForm(forms.Form):
    task_id = forms.CharField(widget=forms.HiddenInput, required=False)
    run_key = forms.CharField(widget=forms.HiddenInput, required=False)
    two_factor_code = forms.CharField(
        widget=forms.TextInput(attrs={"class": "form-control otp"})
    )


class PasswordIframeToggleTests(SimpleTestCase):
    def test_password_templates_render_show_hide_toggle(self):
        for name in (
            "dashboard/iframe_form.html",
            "dashboard/password_form.html",
        ):
            with self.subTest(template=name):
                html = get_template(name).render({"form": PasswordForm()})
                self.assertIn('type="password"', html)
                self.assertIn('data-password-toggle="id_password"', html)
                self.assertIn('aria-pressed="false"', html)
                self.assertIn('class="icon-eye"', html)
                self.assertIn('class="icon-eye-off"', html)
                self.assertIn("input.type = show", html)

    def test_otp_iframe_has_no_password_toggle(self):
        html = get_template("dashboard/iframe_form.html").render(
            {"form": OtpForm()}
        )
        self.assertNotIn('data-password-toggle="id_password"', html)
        self.assertIn("Enter your ITSM OTP", html)
