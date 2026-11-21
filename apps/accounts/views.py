import json
from django.shortcuts import render, redirect
from django.contrib.auth import login, logout, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.views.decorators.http import require_POST
from django.http import JsonResponse
from django.contrib.auth.forms import PasswordChangeForm
from .forms import LoginForm, UserProfileForm, UserSettingsForm
from .models import UserProfile, UserSettings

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
            next_url = request.GET.get('next')
            if next_url:
                return redirect(next_url)
            return redirect('accounts:profile')
    else:
        form = LoginForm()

    return render(request, 'modules/accounts/login.html', {'form': form})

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
