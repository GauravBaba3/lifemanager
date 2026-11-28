from decimal import Decimal
from django.contrib.auth.decorators import login_required
from django.shortcuts import render


@login_required
def steps_prototype_view(request):
    """
    Milestone 1 Real-Device Hardware & Sensor Calibration Prototype (`/steps/prototype/`).
    Reuses UserProfile physical estimation defaults (`stride_length_cm`, `body_weight_kg`)
    and UserSettings wake lock preference without persisting full step tables before validation.
    """
    profile = getattr(request.user, 'profile', None)
    settings_obj = getattr(request.user, 'settings', None)

    stride_cm = float(profile.stride_length_cm) if (profile and profile.stride_length_cm) else 76.2
    body_weight_kg = float(profile.body_weight_kg) if (profile and profile.body_weight_kg is not None) else None
    wake_lock_default = bool(settings_obj and settings_obj.enable_wake_lock_default)
    user_tz = settings_obj.timezone if (settings_obj and settings_obj.timezone) else 'Asia/Kolkata'

    return render(request, 'modules/steps/prototype.html', {
        'stride_length_cm': round(stride_cm, 2),
        'body_weight_kg': round(body_weight_kg, 2) if body_weight_kg is not None else None,
        'wake_lock_default': wake_lock_default,
        'user_timezone': user_tz,
        'proto_config': {
            'stride_length_cm': round(stride_cm, 2),
            'body_weight_kg': round(body_weight_kg, 2) if body_weight_kg is not None else None,
            'wake_lock_default': wake_lock_default,
            'default_alpha_gravity': 0.85,
            'default_beta_smooth': 0.40,
            'hand_preset': {'threshold': 1.15, 'min_step_ms': 320, 'alpha': 0.84, 'beta': 0.42},
            'pocket_preset': {'threshold': 1.45, 'min_step_ms': 340, 'alpha': 0.88, 'beta': 0.35},
        },
    })
