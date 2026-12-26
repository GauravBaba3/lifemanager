import re
import secrets
import uuid
import zoneinfo

from django import forms
from django.contrib.auth import authenticate, password_validation
from django.contrib.auth.forms import PasswordChangeForm
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils.translation import gettext_lazy as _

from .models import User, UserProfile, UserSettings


def _generate_unique_username(email):
    """Derive a unique URL-safe username from an email local-part within 50 chars."""
    local_part = (email.split('@', 1)[0] or '').lower()
    base = re.sub(r'[^a-z0-9._-]', '', local_part)[:36].strip('._-') or 'user'
    if not User.objects.filter(username__iexact=base).exists():
        return base
    for _ in range(10):
        candidate = f"{base[:43]}-{secrets.token_hex(3)}"
        if not User.objects.filter(username__iexact=candidate).exists():
            return candidate
    return f"user-{uuid.uuid4().hex[:12]}"


class RegisterForm(forms.Form):
    first_name = forms.CharField(
        label=_("First Name"),
        max_length=50,
        required=False,
        widget=forms.TextInput(attrs={
            'class': 'form-input',
            'placeholder': 'Optional',
            'autocomplete': 'given-name',
        }),
    )
    last_name = forms.CharField(
        label=_("Last Name"),
        max_length=50,
        required=False,
        widget=forms.TextInput(attrs={
            'class': 'form-input',
            'placeholder': 'Optional',
            'autocomplete': 'family-name',
        }),
    )
    email = forms.EmailField(
        label=_("Email Address"),
        widget=forms.EmailInput(attrs={
            'class': 'form-input',
            'placeholder': 'your.email@example.com',
            'autocomplete': 'email',
            'autofocus': True,
            'required': True,
        }),
    )
    password1 = forms.CharField(
        label=_("Password"),
        strip=False,
        widget=forms.PasswordInput(attrs={
            'class': 'form-input',
            'placeholder': '••••••••',
            'autocomplete': 'new-password',
            'required': True,
        }),
    )
    password2 = forms.CharField(
        label=_("Confirm Password"),
        strip=False,
        widget=forms.PasswordInput(attrs={
            'class': 'form-input',
            'placeholder': '••••••••',
            'autocomplete': 'new-password',
            'required': True,
        }),
    )

    def clean_email(self):
        email = (self.cleaned_data.get('email') or '').strip().lower()
        if email and User.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError(_("An account with this email address already exists."))
        return email

    def clean(self):
        cleaned_data = super().clean()
        password1 = cleaned_data.get('password1')
        password2 = cleaned_data.get('password2')

        if password1 and password2 and password1 != password2:
            self.add_error('password2', _("Passwords do not match. Please enter the same password twice."))

        if password1:
            email = cleaned_data.get('email', '')
            candidate = User(
                email=email,
                username=_generate_unique_username(email) if email else 'user',
                first_name=(cleaned_data.get('first_name') or '').strip(),
                last_name=(cleaned_data.get('last_name') or '').strip(),
            )
            try:
                password_validation.validate_password(password1, user=candidate)
            except ValidationError as exc:
                self.add_error('password1', exc)
        return cleaned_data

    def save(self):
        email = self.cleaned_data['email']
        first_name = (self.cleaned_data.get('first_name') or '').strip()
        last_name = (self.cleaned_data.get('last_name') or '').strip()
        password = self.cleaned_data['password1']
        username = _generate_unique_username(email)

        with transaction.atomic():
            user = User.objects.create_user(
                email=email,
                username=username,
                password=password,
                first_name=first_name,
                last_name=last_name,
            )
            UserProfile.objects.get_or_create(user=user)
            UserSettings.objects.get_or_create(user=user)
        return user

def get_timezone_choices():
    """
    Returns sorted list of standard IANA timezone choices using Python's zoneinfo.
    Compatible across Windows and Linux/Render with tzdata.
    """
    common_prefixes = (
        'Africa/', 'America/', 'Antarctica/', 'Arctic/', 'Asia/',
        'Atlantic/', 'Australia/', 'Europe/', 'Indian/', 'Pacific/', 'UTC'
    )
    zones = sorted([
        tz for tz in zoneinfo.available_timezones()
        if tz.startswith(common_prefixes) or tz == 'UTC'
    ])
    return [(tz, tz) for tz in zones]

class LoginForm(forms.Form):
    email = forms.EmailField(
        label=_("Email Address"),
        widget=forms.EmailInput(attrs={
            'class': 'form-input',
            'placeholder': 'your.email@example.com',
            'autocomplete': 'email',
            'autofocus': True,
            'required': True,
        })
    )
    password = forms.CharField(
        label=_("Password"),
        widget=forms.PasswordInput(attrs={
            'class': 'form-input',
            'placeholder': '••••••••',
            'autocomplete': 'current-password',
            'required': True,
        })
    )

    def clean(self):
        cleaned_data = super().clean()
        email = cleaned_data.get('email')
        password = cleaned_data.get('password')

        if email and password:
            self.user = authenticate(username=email.lower().strip(), password=password)
            if self.user is None:
                raise forms.ValidationError(_("Invalid email address or password. Please try again."))
            if not self.user.is_active:
                raise forms.ValidationError(_("This account is currently disabled."))
        return cleaned_data

    def get_user(self):
        return getattr(self, 'user', None)

class UserProfileForm(forms.ModelForm):
    first_name = forms.CharField(
        label=_("First Name"),
        max_length=50,
        required=False,
        widget=forms.TextInput(attrs={'class': 'form-input'})
    )
    last_name = forms.CharField(
        label=_("Last Name"),
        max_length=50,
        required=False,
        widget=forms.TextInput(attrs={'class': 'form-input'})
    )

    class Meta:
        model = UserProfile
        fields = ['profile_picture_url', 'date_of_birth', 'stride_length_cm', 'body_weight_kg', 'bio']
        widgets = {
            'profile_picture_url': forms.URLInput(attrs={'class': 'form-input', 'placeholder': 'https://example.com/photo.jpg'}),
            'date_of_birth': forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}),
            'stride_length_cm': forms.NumberInput(attrs={'class': 'form-input', 'step': '0.1', 'min': '20', 'max': '150'}),
            'body_weight_kg': forms.NumberInput(attrs={'class': 'form-input', 'step': '0.1', 'min': '20', 'max': '300', 'placeholder': 'Optional'}),
            'bio': forms.Textarea(attrs={'class': 'form-input', 'rows': 3, 'placeholder': 'Brief personal notes...'}),
        }

    def __init__(self, *args, **kwargs):
        user = kwargs.pop('user', None)
        super().__init__(*args, **kwargs)
        if user:
            self.fields['first_name'].initial = user.first_name
            self.fields['last_name'].initial = user.last_name

    def save(self, user=None, commit=True):
        profile = super().save(commit=commit)
        if user:
            user.first_name = self.cleaned_data['first_name']
            user.last_name = self.cleaned_data['last_name']
            if commit:
                user.save(update_fields=['first_name', 'last_name'])
        return profile

class UserSettingsForm(forms.ModelForm):
    timezone = forms.ChoiceField(
        label=_("Timezone"),
        choices=get_timezone_choices,
        widget=forms.Select(attrs={'class': 'form-select'})
    )

    class Meta:
        model = UserSettings
        fields = [
            'theme', 'timezone', 'date_format', 'time_format', 'first_day_of_week',
            'currency_code', 'currency_symbol', 'number_format',
            'recycle_bin_retention_days', 'enable_wake_lock_default', 'enable_browser_notifications'
        ]
        widgets = {
            'theme': forms.Select(attrs={'class': 'form-select'}),
            'date_format': forms.TextInput(attrs={'class': 'form-input', 'placeholder': 'DD/MM/YYYY'}),
            'time_format': forms.Select(attrs={'class': 'form-select'}),
            'first_day_of_week': forms.Select(attrs={'class': 'form-select'}),
            'currency_code': forms.TextInput(attrs={'class': 'form-input', 'placeholder': 'INR'}),
            'currency_symbol': forms.TextInput(attrs={'class': 'form-input', 'placeholder': '₹'}),
            'number_format': forms.Select(attrs={'class': 'form-select'}),
            'recycle_bin_retention_days': forms.NumberInput(attrs={'class': 'form-input', 'min': '1', 'max': '365'}),
            'enable_wake_lock_default': forms.CheckboxInput(attrs={'class': 'form-checkbox'}),
            'enable_browser_notifications': forms.CheckboxInput(attrs={'class': 'form-checkbox'}),
        }
