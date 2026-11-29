import json
from pathlib import Path

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.templatetags.static import static
from django.views.decorators.cache import cache_control
from django.views.decorators.http import require_GET, require_POST

from .models import OfflineSyncReceipt
from .services import MAX_BATCH_SIZE, OFFLINE_RECEIPT_TTL_DAYS, PWAService


@require_GET
@cache_control(public=True, max_age=3600)
def manifest_view(request):
    """Web App Manifest configured for Mineral Vellum & Botanical Pine Studio."""
    manifest = {
        'id': '/',
        'name': 'LifeManager — Personal Life Management System',
        'short_name': 'LifeManager',
        'description': 'Personal routines, tasks, habits, goals, notes, finance, study, events, and calendar.',
        'start_url': '/dashboard/',
        'scope': '/',
        'display': 'standalone',
        'orientation': 'any',
        'background_color': '#F7F5F0',
        'theme_color': '#1F4D3A',
        'icons': [
            {
                'src': static('icons/icon-192.png'),
                'sizes': '192x192',
                'type': 'image/png',
                'purpose': 'any',
            },
            {
                'src': static('icons/icon-512.png'),
                'sizes': '512x512',
                'type': 'image/png',
                'purpose': 'any',
            },
            {
                'src': static('icons/icon-maskable-512.png'),
                'sizes': '512x512',
                'type': 'image/png',
                'purpose': 'maskable',
            },
        ],
    }
    return JsonResponse(manifest, content_type='application/manifest+json')


@require_GET
def service_worker_view(request):
    """
    Serves the root Service Worker with Service-Worker-Allowed: / and no-cache headers
    so browser updates pick up cache/exclusion changes cleanly.
    """
    sw_path = Path(settings.BASE_DIR) / 'static' / 'js' / 'sw.js'
    content = sw_path.read_text(encoding='utf-8')
    response = HttpResponse(content, content_type='application/javascript; charset=utf-8')
    response['Service-Worker-Allowed'] = '/'
    response['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    return response


@require_GET
def offline_page_view(request):
    """Cached offline shell page supporting local scratch queue inspection and safe sync trigger."""
    return render(request, 'modules/pwa/offline.html', {
        'offline_ttl_days': OFFLINE_RECEIPT_TTL_DAYS,
    })


@login_required
@require_POST
def sync_batch_api(request):
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({'ok': False, 'error': 'Invalid JSON payload.'}, status=400)

    if not isinstance(payload, dict):
        return JsonResponse({'ok': False, 'error': 'JSON object expected.'}, status=400)

    try:
        outcome = PWAService.process_sync_batch(request.user, payload.get('items'))
    except ValidationError as exc:
        msg = exc.messages[0] if getattr(exc, 'messages', None) else str(exc)
        return JsonResponse({'ok': False, 'error': msg}, status=400)

    return JsonResponse(outcome)


@login_required
@require_GET
def sync_status_api(request):
    PWAService.purge_expired_receipts(user=request.user)
    receipts_count = OfflineSyncReceipt.objects.filter(user=request.user).count()
    return JsonResponse({
        'ok': True,
        'max_batch_size': MAX_BATCH_SIZE,
        'ttl_days': OFFLINE_RECEIPT_TTL_DAYS,
        'active_receipts_count': receipts_count,
    })
