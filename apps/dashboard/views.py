import json

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_POST

from .services import DashboardService


@login_required
def dashboard_view(request):
    context = DashboardService.build_dashboard_context(request.user)
    return render(request, 'modules/dashboard/index.html', context)


@login_required
@require_POST
def save_layout_api(request):
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({'ok': False, 'error': 'Invalid JSON payload.'}, status=400)

    try:
        normalized = DashboardService.save_layout(request.user, payload)
    except ValidationError as exc:
        msg = exc.messages[0] if getattr(exc, 'messages', None) else str(exc)
        return JsonResponse({'ok': False, 'error': msg}, status=400)

    return JsonResponse({'ok': True, 'layout': normalized})


@login_required
@require_POST
def reset_layout_api(request):
    default_cfg = DashboardService.reset_layout(request.user)
    return JsonResponse({'ok': True, 'layout': default_cfg})
