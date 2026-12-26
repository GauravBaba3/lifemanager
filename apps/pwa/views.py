from pathlib import Path

from django.conf import settings
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.templatetags.static import static
from django.views.decorators.cache import cache_control
from django.views.decorators.http import require_GET


@require_GET
@cache_control(public=True, max_age=3600)
def manifest_view(request):
    """Web App Manifest configured for Mineral Vellum & Botanical Pine Studio."""
    manifest = {
        'id': '/',
        'name': 'LifeManager — Personal Life Management System',
        'short_name': 'LifeManager',
        'description': 'Personal tasks, habits, goals, notes, finance, study, events, and calendar.',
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
    for Web Push delivery and static shell caching.
    """
    sw_path = Path(settings.BASE_DIR) / 'static' / 'js' / 'sw.js'
    content = sw_path.read_text(encoding='utf-8')
    response = HttpResponse(content, content_type='application/javascript; charset=utf-8')
    response['Service-Worker-Allowed'] = '/'
    response['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    return response


@require_GET
def offline_page_view(request):
    """Tenant-neutral fallback page rendered while offline."""
    return render(request, 'modules/pwa/offline.html')
