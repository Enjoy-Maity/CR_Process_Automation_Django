"""Forms for authentication, task credential prompts, and user settings.

Covers login (``LoginForm``), mid-run interactive prompts awaiting an operator's
2FA code or password (``TwoFactorAuthForm``, ``PasswordAuthForm``), and signed-in
self-service credential updates (``NiamCredentialsForm``, ``ChangePasswordForm``).
Imported by ``dashboard.views`` and exercised in ``Tests.dashboard.test_dashboard``.
"""

import re

from django import forms
from django.contrib.auth.password_validation import validate_password


class TwoFactorAuthForm(forms.Form):
    """Collect a 6-digit two-factor authentication code during a task run.

    ``task_id`` and ``run_key`` are hidden fields that bind the submitted code
    back to the specific automation task and ``TaskRun`` paused waiting for OTP.
    """
    two_factor_code = forms.CharField(
        max_length=6,
        min_length=6,
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Enter 6-digit 2FA'}),
        required=True,
        label="2FA Code"
    )
    task_id = forms.CharField(widget=forms.HiddenInput(), required=True)
    run_key = forms.CharField(widget=forms.HiddenInput(), required=True)


class PasswordAuthForm(forms.Form):
    """Collect a password interactively while an automation task is running.

    ``task_id`` and ``run_key`` are hidden fields correlating the submission
    with the paused task and ``TaskRun`` awaiting credentials.
    """
    password = forms.CharField(
        max_length=128,
        widget=forms.PasswordInput(attrs={
            'class': 'form-control',
            'placeholder': 'Enter your password',
            'autocomplete': 'current-password',
        }),
        required=True,
        label="Password"
    )
    task_id = forms.CharField(widget=forms.HiddenInput(), required=True)
    run_key = forms.CharField(widget=forms.HiddenInput(), required=True)


class LoginForm(forms.Form):
    """Simple username/password form for the application login view."""
    username = forms.CharField(max_length=150)
    password = forms.CharField(widget=forms.PasswordInput)


class NiamCredentialsForm(forms.Form):
    """Form for a user to update their own NIAM OLM ID and NIAM Password.

    Validates OLM IDs against ``^[A-Za-z0-9._-]{3,100}$`` and passwords against
    ``^(?=.*[A-Za-z])(?=.*\\d).{8,128}$`` (8-128 chars, at least one letter and
    one digit), and requires the confirmation password to match.
    """

    niam_olm_id = forms.CharField(
        max_length=100,
        required=True,
        label="NIAM OLM ID",
        widget=forms.TextInput(attrs={
            "class": "niam-cred-input",
            "placeholder": "Enter your NIAM OLM ID",
            "autocomplete": "off",
            "maxlength": "100",
        }),
        error_messages={
            "required": "NIAM OLM ID is required.",
            "max_length": "NIAM OLM ID must be 100 characters or fewer.",
        },
    )
    niam_password = forms.CharField(
        max_length=128,
        min_length=8,
        required=True,
        label="NIAM Password",
        widget=forms.PasswordInput(attrs={
            "class": "niam-cred-input",
            "placeholder": "Enter your NIAM password",
            "autocomplete": "new-password",
            "maxlength": "128",
        }),
        error_messages={
            "required": "NIAM Password is required.",
            "min_length": "NIAM Password must be at least 8 characters.",
            "max_length": "NIAM Password must be 128 characters or fewer.",
        },
    )
    confirm_niam_password = forms.CharField(
        max_length=128,
        min_length=8,
        required=True,
        label="Confirm NIAM Password",
        widget=forms.PasswordInput(attrs={
            "class": "niam-cred-input",
            "placeholder": "Re-enter your NIAM password",
            "autocomplete": "new-password",
            "maxlength": "128",
        }),
        error_messages={
            "required": "Please confirm your NIAM Password.",
            "min_length": "Confirm password must be at least 8 characters.",
        },
    )

    _OLM_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{3,100}$")
    _PASSWORD_PATTERN = re.compile(r"^(?=.*[A-Za-z])(?=.*\d).{8,128}$")

    def clean_niam_olm_id(self):
        """Validate and strip the submitted NIAM OLM ID.

        Returns:
            str: Stripped OLM ID matching the allowed character set and length.

        Raises:
            forms.ValidationError: If missing or not matching ``_OLM_ID_PATTERN``.
        """
        value = (self.cleaned_data.get("niam_olm_id") or "").strip()
        if not value:
            raise forms.ValidationError("NIAM OLM ID is required.")
        if not self._OLM_ID_PATTERN.match(value):
            raise forms.ValidationError(
                "NIAM OLM ID must be 3-100 characters and may only contain "
                "letters, digits, dots, underscores, or hyphens (no spaces)."
            )
        return value

    def clean_niam_password(self):
        """Validate the submitted NIAM password strength and character rules.

        Returns:
            str: The validated NIAM password (unstripped).

        Raises:
            forms.ValidationError: If empty or not matching ``_PASSWORD_PATTERN``.
        """
        value = self.cleaned_data.get("niam_password") or ""
        if not value:
            raise forms.ValidationError("NIAM Password is required.")
        if not self._PASSWORD_PATTERN.match(value):
            raise forms.ValidationError(
                "NIAM Password must be 8-128 characters and include at least "
                "one letter and one digit."
            )
        return value

    def clean(self):
        """Cross-field check: require password and confirmation to match.

        Returns:
            dict: Cleaned form data; on mismatch, ``confirm_niam_password`` is
                removed and an error is attached to that field.
        """
        cleaned_data = super().clean()
        password = cleaned_data.get("niam_password")
        confirm = cleaned_data.get("confirm_niam_password")
        if password and confirm and password != confirm:
            self.add_error(
                "confirm_niam_password",
                "NIAM Password and Confirm NIAM Password do not match.",
            )
        return cleaned_data


class ChangePasswordForm(forms.Form):
    """Change the signed-in user's own application password.

    Checks ``current_password`` against the ``user`` passed to ``__init__``,
    runs Django's password validators on ``new_password``, and rejects a new
    password equal to the current one or a mismatched confirmation.
    """

    current_password = forms.CharField(
        max_length=128,
        required=True,
        label="Current Password",
        widget=forms.PasswordInput(attrs={
            "class": "niam-cred-input",
            "placeholder": "Enter your current password",
            "autocomplete": "current-password",
            "maxlength": "128",
        }),
        error_messages={"required": "Current password is required."},
    )
    new_password = forms.CharField(
        max_length=128,
        min_length=8,
        required=True,
        label="New Password",
        widget=forms.PasswordInput(attrs={
            "class": "niam-cred-input",
            "placeholder": "Enter a new password",
            "autocomplete": "new-password",
            "maxlength": "128",
        }),
        error_messages={
            "required": "New password is required.",
            "min_length": "New password must be at least 8 characters.",
            "max_length": "New password must be 128 characters or fewer.",
        },
    )
    confirm_password = forms.CharField(
        max_length=128,
        min_length=8,
        required=True,
        label="Confirm New Password",
        widget=forms.PasswordInput(attrs={
            "class": "niam-cred-input",
            "placeholder": "Re-enter the new password",
            "autocomplete": "new-password",
            "maxlength": "128",
        }),
        error_messages={
            "required": "Please confirm the new password.",
            "min_length": "Confirm password must be at least 8 characters.",
        },
    )

    def __init__(self, *args, user=None, **kwargs):
        """Bind the target user account for password verification.

        Args:
            *args: Positional arguments forwarded to ``forms.Form.__init__``.
            user (AbstractUser | None): Signed-in user whose password is being
                changed. If None, ``clean_current_password`` always fails.
            **kwargs: Keyword arguments forwarded to ``forms.Form.__init__``.
        """
        self.user = user
        super().__init__(*args, **kwargs)

    def clean_current_password(self):
        """Verify that ``current_password`` matches the bound user's password.

        Returns:
            str: The verified current password.

        Raises:
            forms.ValidationError: If ``self.user`` is None or the password is wrong.
        """
        value = self.cleaned_data.get("current_password") or ""
        if self.user is None or not self.user.check_password(value):
            raise forms.ValidationError("Current password is incorrect.")
        return value

    def clean_new_password(self):
        """Validate ``new_password`` with Django's configured password validators.

        Returns:
            str: The validated new password.

        Raises:
            django.core.exceptions.ValidationError: If a password validator
                rejects the value (length, similarity, common or numeric).
        """
        value = self.cleaned_data.get("new_password") or ""
        validate_password(value, self.user)
        return value

    def clean(self):
        """Cross-field checks: new differs from current and matches confirmation.

        Returns:
            dict: Cleaned data; any field with an attached error is removed
                from ``cleaned_data`` by ``add_error``.
        """
        cleaned_data = super().clean()
        current = cleaned_data.get("current_password")
        new = cleaned_data.get("new_password")
        confirm = cleaned_data.get("confirm_password")
        if current and new and new == current:
            self.add_error(
                "new_password",
                "New password must be different from the current password.",
            )
        if new and confirm and new != confirm:
            self.add_error(
                "confirm_password",
                "New password and confirmation do not match.",
            )
        return cleaned_data
