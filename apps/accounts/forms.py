from __future__ import annotations

import re
from django import forms
from django.contrib.auth.hashers import make_password
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Q

from apps.accounts.models import User

# Matches exact format: 3 digits - 2 digits - 3 digits (total 8 numbers, e.g. 123-12-134)
STUDENT_ID_PATTERN = re.compile(r"^\d{3}-\d{2}-\d{3}$")
OTP_CODE_PATTERN = re.compile(r"^\d{6}$")


class StudentRegistrationForm(forms.Form):
    full_name = forms.CharField(max_length=150, label="Full Name")
    student_id = forms.CharField(max_length=32, label="Student ID")
    email = forms.EmailField(label="DIU Email")
    password = forms.CharField(
        widget=forms.PasswordInput,
        min_length=8,
        label="New Password",
    )
    confirm_password = forms.CharField(
        widget=forms.PasswordInput,
        label="Confirm Password",
    )

    def clean_full_name(self) -> str:
        name = self.cleaned_data["full_name"].strip()
        if len(name) < 2:
            raise forms.ValidationError("Please enter your full name.")
        return name

    def clean_student_id(self) -> str:
        student_id = self.cleaned_data["student_id"].strip()
        if not STUDENT_ID_PATTERN.match(student_id):
            raise forms.ValidationError(
                "Student ID must match format XXX-XX-XXX (total 8 digits, e.g. 123-12-134)."
            )
        if User.objects.filter(
            Q(username__iexact=student_id) | Q(institutional_id__iexact=student_id)
        ).exists():
            raise forms.ValidationError("This Student ID is already registered.")
        return student_id

    def clean_email(self) -> str:
        email = self.cleaned_data["email"].strip().lower()
        if not email.endswith("@diu.edu.bd"):
            raise forms.ValidationError("Email must end with @diu.edu.bd.")
        if User.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError("This DIU email is already registered.")
        return email

    def clean(self) -> dict:
        cleaned = super().clean()
        password = cleaned.get("password")
        confirm_password = cleaned.get("confirm_password")

        if password and confirm_password:
            if password != confirm_password:
                self.add_error("confirm_password", "Passwords do not match.")
            else:
                temp_user = User(
                    username=cleaned.get("student_id", ""),
                    institutional_id=cleaned.get("student_id", ""),
                    email=cleaned.get("email", ""),
                    first_name=cleaned.get("full_name", ""),
                )
                try:
                    validate_password(password, user=temp_user)
                except DjangoValidationError as exc:
                    for err in exc.messages:
                        self.add_error("password", err)
        return cleaned

    def build_pending_payload(self) -> dict[str, str]:
        """Return hashed registration data for session storage without creating a DB User yet."""
        return {
            "full_name": self.cleaned_data["full_name"],
            "student_id": self.cleaned_data["student_id"],
            "email": self.cleaned_data["email"],
            "password_hash": make_password(self.cleaned_data["password"]),
        }


class OTPVerificationForm(forms.Form):
    otp_code = forms.CharField(max_length=6, min_length=6, label="6-Digit OTP")

    def clean_otp_code(self) -> str:
        code = self.cleaned_data["otp_code"].strip()
        if not OTP_CODE_PATTERN.match(code):
            raise forms.ValidationError("Enter the 6-digit numeric OTP sent to your email.")
        return code


class ForgotPasswordRequestForm(forms.Form):
    identifier = forms.CharField(max_length=150, label="Student ID or DIU Email")

    def clean_identifier(self) -> str:
        return self.cleaned_data["identifier"].strip()


class ForgotPasswordResetForm(forms.Form):
    otp_code = forms.CharField(max_length=6, min_length=6, label="6-Digit OTP")
    new_password = forms.CharField(
        widget=forms.PasswordInput,
        min_length=8,
        label="New Password",
    )
    confirm_password = forms.CharField(
        widget=forms.PasswordInput,
        label="Confirm Password",
    )

    def __init__(self, *args, user: User | None = None, **kwargs) -> None:
        self.user = user
        super().__init__(*args, **kwargs)

    def clean_otp_code(self) -> str:
        code = self.cleaned_data["otp_code"].strip()
        if not OTP_CODE_PATTERN.match(code):
            raise forms.ValidationError("Enter the 6-digit numeric OTP sent to your email.")
        return code

    def clean(self) -> dict:
        cleaned = super().clean()
        password = cleaned.get("new_password")
        confirm_password = cleaned.get("confirm_password")

        if password and confirm_password:
            if password != confirm_password:
                self.add_error("confirm_password", "Passwords do not match.")
            else:
                try:
                    validate_password(password, user=self.user)
                except DjangoValidationError as exc:
                    for err in exc.messages:
                        self.add_error("new_password", err)
        return cleaned
