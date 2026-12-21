from django.core.cache import cache
from django.db import DatabaseError, OperationalError, ProgrammingError
from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_safe

from accounts import context_processors as accounts_context_processors
from accounts.models import SystemSettings

DEFAULT_PWA_NAME = 'نظام إدارة الصيانة الطبية'
DEFAULT_PWA_SHORT_NAME = 'الصيانة الطبية'


def _get_cached_system_settings():
    """Return cached SystemSettings with a safe fallback when DB is unavailable."""
    helper = getattr(accounts_context_processors, '_get_cached_system_settings', None)
    if callable(helper):
        return helper()

    cache_key = accounts_context_processors.SYSTEM_SETTINGS_CACHE_KEY
    cached_settings = cache.get(cache_key)
    if cached_settings is not None:
        return cached_settings

    try:
        settings_obj = SystemSettings.get_solo()
    except (DatabaseError, OperationalError, ProgrammingError):
        settings_obj = accounts_context_processors.get_default_system_settings()

    cache.set(cache_key, settings_obj, accounts_context_processors.SYSTEM_SETTINGS_CACHE_TIMEOUT)
    return settings_obj


def _resolve_pwa_app_name(settings_obj):
    organization_name = (getattr(settings_obj, 'organization_name', '') or '').strip()
    system_name = (getattr(settings_obj, 'system_name', '') or '').strip()
    return organization_name or system_name or DEFAULT_PWA_NAME


@require_safe
def webmanifest_view(request):
    """Serve the dynamic PWA Web App Manifest without requiring authentication."""
    settings_obj = _get_cached_system_settings()
    app_name = _resolve_pwa_app_name(settings_obj)

    manifest = {
        'id': '/',
        'name': app_name,
        'short_name': DEFAULT_PWA_SHORT_NAME,
        'description': 'نظام إدارة طلبات الصيانة الطبية وقطع الغيار ومتابعة فرق الصيانة.',
        'lang': 'ar',
        'dir': 'rtl',
        'start_url': '/',
        'scope': '/',
        'display': 'standalone',
        'background_color': '#F8FAFC',
        'theme_color': '#0F766E',
        'icons': [
            {
                'src': '/static/pwa/icons/icon-192x192.png',
                'sizes': '192x192',
                'type': 'image/png',
                'purpose': 'any',
            },
            {
                'src': '/static/pwa/icons/icon-192x192.png',
                'sizes': '192x192',
                'type': 'image/png',
                'purpose': 'maskable',
            },
            {
                'src': '/static/pwa/icons/icon-512x512.png',
                'sizes': '512x512',
                'type': 'image/png',
                'purpose': 'any',
            },
            {
                'src': '/static/pwa/icons/icon-512x512.png',
                'sizes': '512x512',
                'type': 'image/png',
                'purpose': 'maskable',
            },
        ],
    }

    response = JsonResponse(
        manifest,
        content_type='application/manifest+json; charset=utf-8',
        json_dumps_params={'ensure_ascii': False},
    )
    response['Cache-Control'] = 'no-cache'
    return response


@require_safe
def service_worker_view(request):
    """Serve the root-scoped Service Worker script with strict revalidation headers."""
    response = render(request, 'pwa/sw.js', content_type='application/javascript; charset=utf-8')
    response['Service-Worker-Allowed'] = '/'
    response['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    return response


@require_safe
def offline_view(request):
    """Serve the self-contained Arabic offline fallback page."""
    return render(request, 'pwa/offline.html')
