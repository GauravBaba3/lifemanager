/**
 * Registers the root Service Worker (/sw.js) and updates connection status UI cleanly
 * using honest feature detection (falling back to window `online` listener + manual Sync).
 */
(function () {
  'use strict';

  async function refreshConnectionBanner() {
    const banner = document.getElementById('pwa-offline-banner');
    const textEl = document.getElementById('pwa-offline-text');
    const syncBtn = document.getElementById('pwa-sync-now-btn');
    if (!banner || !textEl) return;

    let pendingCount = 0;
    if (window.LifeManagerOffline && typeof window.LifeManagerOffline.getPendingCount === 'function') {
      try {
        pendingCount = await window.LifeManagerOffline.getPendingCount();
      } catch (_err) {
        pendingCount = 0;
      }
    }

    const isOffline = !navigator.onLine;
    if (!isOffline && pendingCount === 0) {
      banner.style.display = 'none';
      return;
    }

    banner.style.display = 'flex';
    if (isOffline) {
      textEl.textContent =
        pendingCount > 0
          ? `Offline mode: ${pendingCount} queued change(s) stored locally (up to 30 days).`
          : 'Offline mode: cached layout assets loaded; reconnect to view or save live records.';
      if (syncBtn) syncBtn.style.display = 'none';
    } else {
      textEl.textContent = `${pendingCount} offline change(s) ready to sync.`;
      if (syncBtn) syncBtn.style.display = 'inline-flex';
    }
  }

  document.addEventListener('DOMContentLoaded', () => {
    if ('serviceWorker' in navigator) {
      navigator.serviceWorker
        .register('/sw.js', { scope: '/' })
        .then((reg) => {
          navigator.serviceWorker.addEventListener('message', (event) => {
            if (event.data && event.data.type === 'LM_SYNC_TRIGGER' && window.LifeManagerOffline) {
              window.LifeManagerOffline.syncNow().catch(() => {});
            }
          });
          if ('sync' in reg && window.LifeManagerOffline) {
            window.addEventListener('lm:offline-queue-updated', () => {
              reg.sync.register('lifemanager-offline-sync').catch(() => {});
            });
          }
        })
        .catch(() => {});
    }

    const syncBtn = document.getElementById('pwa-sync-now-btn');
    syncBtn?.addEventListener('click', () => {
      if (window.LifeManagerOffline) {
        window.LifeManagerOffline.syncNow().then(() => refreshConnectionBanner()).catch(() => {});
      }
    });

    window.addEventListener('online', refreshConnectionBanner);
    window.addEventListener('offline', refreshConnectionBanner);
    window.addEventListener('lm:offline-queue-updated', refreshConnectionBanner);
    refreshConnectionBanner();
  });
})();
