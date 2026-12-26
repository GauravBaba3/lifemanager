import json
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login, logout, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import PasswordChangeForm
from django.db import IntegrityError
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_POST
from .forms import LoginForm, RegisterForm, UserProfileForm, UserSettingsForm
from .models import UserProfile, UserSettings


def _get_safe_next_url(request):
    next_url = request.POST.get('next') or request.GET.get('next')
    if next_url and url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return next_url
    return None


def login_view(request):
    """
    User login view supporting email and password authentication.
    """
    if request.user.is_authenticated:
        return redirect('accounts:profile')

    if request.method == 'POST':
        form = LoginForm(request.POST)
        if form.is_valid():
            user = form.get_user()
            login(request, user)
            messages.success(request, f"Welcome back, {user.full_name}!")
            safe_next = _get_safe_next_url(request)
            if safe_next:
                return redirect(safe_next)
            return redirect('accounts:profile')
    else:
        form = LoginForm()

    return render(request, 'modules/accounts/login.html', {
        'form': form,
        'allow_public_signup': getattr(settings, 'ALLOW_PUBLIC_SIGNUP', True),
        'next_url': request.GET.get('next') or request.POST.get('next', ''),
    })


def register_view(request):
    """
    Public user registration view creating isolated personal workspace accounts.
    """
    if request.user.is_authenticated:
        return redirect('dashboard:index')

    if not getattr(settings, 'ALLOW_PUBLIC_SIGNUP', True):
        return render(
            request,
            'modules/accounts/register.html',
            {'signup_disabled': True},
            status=403,
        )

    if request.method == 'POST':
        form = RegisterForm(request.POST)
        if form.is_valid():
            try:
                user = form.save()
            except IntegrityError:
                from .models import User
                if User.objects.filter(email__iexact=form.cleaned_data['email']).exists():
                    form.add_error('email', _("An account with this email address already exists."))
                else:
                    form.add_error(None, _("Unable to create account right now. Please try again."))
            else:
                login(request, user)
                messages.success(request, f"Welcome to LifeManager, {user.full_name}!")
                safe_next = _get_safe_next_url(request)
                if safe_next:
                    return redirect(safe_next)
                return redirect('dashboard:index')
    else:
        form = RegisterForm()

    return render(request, 'modules/accounts/register.html', {
        'form': form,
        'signup_disabled': False,
        'next_url': request.GET.get('next') or request.POST.get('next', ''),
    })

def logout_view(request):
    """
    Logout view terminating session securely.
    """
    if request.user.is_authenticated:
        logout(request)
        messages.info(request, "You have been logged out successfully.")
    return redirect('accounts:login')

@login_required
def profile_view(request):
    """
    View and update personal profile details.
    """
    profile, _ = UserProfile.objects.get_or_create(user=request.user)

    if request.method == 'POST':
        form = UserProfileForm(request.POST, instance=profile, user=request.user)
        if form.is_valid():
            form.save(user=request.user)
            messages.success(request, "Your profile has been updated successfully.")
            return redirect('accounts:profile')
    else:
        form = UserProfileForm(instance=profile, user=request.user)

    return render(request, 'modules/accounts/profile.html', {
        'form': form,
        'profile': profile,
    })

@login_required
def settings_view(request):
    """
    View and update user system settings.
    """
    settings_obj, _ = UserSettings.objects.get_or_create(user=request.user)

    if request.method == 'POST':
        form = UserSettingsForm(request.POST, instance=settings_obj)
        if form.is_valid():
            form.save()
            messages.success(request, "Application settings saved successfully.")
            return redirect('accounts:settings')
    else:
        form = UserSettingsForm(instance=settings_obj)

    return render(request, 'modules/accounts/settings.html', {
        'form': form,
        'settings_obj': settings_obj,
    })

@login_required
def password_change_view(request):
    """
    Change account password securely.
    """
    if request.method == 'POST':
        form = PasswordChangeForm(request.user, request.POST)
        if form.is_valid():
            user = form.save()
            update_session_auth_hash(request, user)
            messages.success(request, "Your password has been changed successfully.")
            return redirect('accounts:profile')
    else:
        form = PasswordChangeForm(request.user)

    return render(request, 'modules/accounts/password_change.html', {'form': form})

@login_required
@require_POST
def theme_toggle_view(request):
    """
    Asynchronous endpoint to persist theme switch ('light', 'dark', 'system').
    """
    try:
        data = json.loads(request.body)
        new_theme = data.get('theme')
        if new_theme in ['light', 'dark', 'system']:
            settings_obj, _ = UserSettings.objects.get_or_create(user=request.user)
            settings_obj.theme = new_theme
            settings_obj.save(update_fields=['theme', 'updated_at'])
            return JsonResponse({'status': 'ok', 'theme': new_theme})
        return JsonResponse({'status': 'error', 'message': 'Invalid theme option'}, status=400)
    except Exception as e:
        return JsonResponse({'status': 'error', 'message': str(e)}, status=500)
