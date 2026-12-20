const CACHE_NAME = 'servicing-static-v5';
const NAV_TIMEOUT_MS = 18000;

const PRECACHE_URLS = [
  '/offline/',
  '/static/pwa/icons/icon-192x192.png',
  '/static/pwa/icons/icon-512x512.png',
  '/static/pwa/icons/apple-touch-icon.png',
];

const NEVER_CACHE_PREFIXES = [
  '/accounts/login/',
  '/accounts/logout/',
  '/licensing/',
  '/accounts/backups/',
  '/system/backups/',
  '/admin/',
  '/manifest.webmanifest',
  '/sw.js',
];

function isNeverCachePath(pathname) {
  return NEVER_CACHE_PREFIXES.some(
    (prefix) =>
      pathname === prefix ||
      pathname.startsWith(prefix) ||
      (prefix.endsWith('/') && pathname === prefix.slice(0, -1))
  );
}

function isJsonOrAjaxRequest(request) {
  const accept = (request.headers.get('Accept') || '').toLowerCase();
  const xRequestedWith = (request.headers.get('X-Requested-With') || '').toLowerCase();
  const hxRequest = (request.headers.get('HX-Request') || '').toLowerCase();
  return accept.includes('application/json') || xRequestedWith === 'xmlhttprequest' || hxRequest === 'true';
}

function isCacheableStaticResponse(response) {
  if (!response || response.status !== 200 || response.type !== 'basic') {
    return false;
  }
  const contentType = (response.headers.get('Content-Type') || '').toLowerCase();
  if (contentType.includes('application/json')) {
    return false;
  }
  return true;
}

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches
      .open(CACHE_NAME)
      .then((cache) => cache.addAll(PRECACHE_URLS))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) =>
        Promise.all(
          keys.filter((key) => key !== CACHE_NAME).map((key) => caches.delete(key))
        )
      )
      .then(() => self.clients.claim())
  );
});

self.addEventListener('message', (event) => {
  if (event.data && event.data.type === 'CLEAR_CACHES') {
    event.waitUntil(
      caches.keys().then((keys) => Promise.all(keys.map((key) => caches.delete(key))))
    );
  }
});

self.addEventListener('fetch', (event) => {
  const { request } = event;

  if (request.method !== 'GET') {
    return;
  }

  let url;
  try {
    url = new URL(request.url);
  } catch (err) {
    return;
  }

  if (url.origin !== self.location.origin) {
    return;
  }

  if (isNeverCachePath(url.pathname) || isJsonOrAjaxRequest(request)) {
    return;
  }

  if (url.pathname.startsWith('/static/')) {
    event.respondWith(
      caches.open(CACHE_NAME).then((cache) =>
        cache.match(request).then((cachedResponse) => {
          if (cachedResponse) {
            event.waitUntil(
              fetch(request)
                .then((networkResponse) => {
                  if (isCacheableStaticResponse(networkResponse)) {
                    return cache.put(request, networkResponse.clone());
                  }
                })
                .catch(() => {})
            );
            return cachedResponse;
          }

          return fetch(request).then((networkResponse) => {
            if (isCacheableStaticResponse(networkResponse)) {
              cache.put(request, networkResponse.clone());
            }
            return networkResponse;
          });
        })
      )
    );
    return;
  }

  if (request.mode === 'navigate') {
    event.respondWith(
      (async () => {
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), NAV_TIMEOUT_MS);
        try {
          return await fetch(request, { signal: controller.signal });
        } catch (err) {
          const offlineResponse = await caches.match('/offline/');
          return (
            offlineResponse ||
            new Response('Offline', {
              status: 503,
              headers: { 'Content-Type': 'text/plain; charset=utf-8' },
            })
          );
        } finally {
          clearTimeout(timer);
        }
      })()
    );
  }
});
