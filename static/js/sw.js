/**
 * LifeManager Service Worker
 * Security-first caching policy:
 * - Precaches static CSS, self-hosted fonts, core static JS, app icons, and neutral /offline/ shell.
 * - NEVER caches authenticated HTML pages or private module routes (/vault/, /finance/, /notes/,
 *   /journal/, /accounts/, /events/, /dashboard/, /calendar/, /common/, /tasks/, /habits/, etc.).
 * - Handles closed-browser Web Push display and notification click navigation.
 */
'use strict';

const CACHE_NAME = 'lifemanager-static-v1';
const OFFLINE_URL = '/offline/';

const PRECACHE_URLS = [
  OFFLINE_URL,
  '/static/css/fonts.css',
  '/static/css/theme.css',
  '/static/css/base.css',
  '/static/css/components.css',
  '/static/css/layout.css',
  '/static/js/app.js',
  '/static/js/pwa-register.js',
  '/static/js/offline-sync.js',
  '/static/icons/icon-192.png',
  '/static/icons/icon-512.png',
];

const CACHEABLE_STATIC_PREFIXES = [
  '/static/css/',
  '/static/fonts/',
  '/static/js/',
  '/static/icons/',
];

const EXCLUDED_PRIVATE_PREFIXES = [
  '/vault/',
  '/finance/',
  '/notes/',
  '/journal/',
  '/accounts/',
  '/events/',
  '/dashboard/',
  '/calendar/',
  '/common/',
  '/tasks/',
  '/habits/',
  '/goals/',
  '/study/',
  '/ideas/',
  '/routines/',
  '/steps/',
  '/pwa/api/',
  '/admin/',
];

function isCacheableStaticRequest(url) {
  if (url.origin !== self.location.origin) return false;
  if (EXCLUDED_PRIVATE_PREFIXES.some((prefix) => url.pathname.startsWith(prefix))) {
    return false;
  }
  return CACHEABLE_STATIC_PREFIXES.some((prefix) => url.pathname.startsWith(prefix));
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
      .then((names) =>
        Promise.all(names.filter((name) => name !== CACHE_NAME).map((name) => caches.delete(name)))
      )
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (event) => {
  const { request } = event;
  if (request.method !== 'GET') {
    return;
  }

  const url = new URL(request.url);
  if (url.origin !== self.location.origin) {
    return;
  }

  // Strictly network-only for HTML navigation requests; only fall back to neutral /offline/ when unreachable.
  if (request.mode === 'navigate') {
    event.respondWith(
      fetch(request).catch(async () => {
        const cachedOffline = await caches.match(OFFLINE_URL);
        return (
          cachedOffline ||
          new Response('Offline. Reconnect to load your workspace.', {
            status: 503,
            headers: { 'Content-Type': 'text/plain; charset=utf-8' },
          })
        );
      })
    );
    return;
  }

  // Strictly network-only for private/authenticated endpoints & non-allowlisted assets.
  if (!isCacheableStaticRequest(url)) {
    return;
  }

  event.respondWith(
    caches.match(request).then((cached) => {
      const networkFetch = fetch(request)
        .then((response) => {
          if (response && response.ok && response.type === 'basic') {
            const copy = response.clone();
            caches.open(CACHE_NAME).then((cache) => cache.put(request, copy));
          }
          return response;
        })
        .catch(() => cached);
      return cached || networkFetch;
    })
  );
});

self.addEventListener('sync', (event) => {
  if (event.tag === 'lifemanager-offline-sync') {
    event.waitUntil(
      self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then((clients) => {
        clients.forEach((client) => client.postMessage({ type: 'LM_SYNC_TRIGGER' }));
      })
    );
  }
});

self.addEventListener('push', (event) => {
  let data = {
    title: 'LifeManager Reminder',
    body: 'You have an upcoming event reminder.',
    url: '/events/notifications/',
    tag: 'lifemanager-reminder',
  };
  if (event.data) {
    try {
      const parsed = event.data.json();
      data = Object.assign({}, data, parsed);
    } catch (_err) {
      data.body = event.data.text() || data.body;
    }
  }
  event.waitUntil(
    self.registration.showNotification(data.title, {
      body: data.body,
      icon: '/static/icons/icon-192.png',
      badge: '/static/icons/icon-192.png',
      tag: data.tag || 'lifemanager-reminder',
      data: { url: data.url || '/events/notifications/' },
    })
  );
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const rawUrl = (event.notification.data && event.notification.data.url) || '/events/notifications/';
  const targetUrl = new URL(rawUrl, self.location.origin).href;

  event.waitUntil(
    self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then((clientList) => {
      for (const client of clientList) {
        if (client.url === targetUrl && 'focus' in client) {
          return client.focus();
        }
      }
      if (self.clients.openWindow) {
        return self.clients.openWindow(targetUrl);
      }
      return undefined;
    })
  );
});
