/**
 * LifeManager IndexedDB Offline Queue & Idempotent Sync Client
 * - Namespaced under DB `lifemanager_offline_v1` with UUIDv4 mutation IDs.
 * - Every queued mutation carries `ownerUserId`; unauthenticated sessions or user switches
 *   wipe prior queued mutations cleanly to guarantee multi-user browser isolation.
 * - Retains items at most 30 days matching server OfflineSyncReceipt TTL.
 */
(function () {
  'use strict';

  const DB_NAME = 'lifemanager_offline_v1';
  const STORE_NAME = 'mutations';
  const DB_VERSION = 1;
  const MAX_AGE_MS = 30 * 24 * 60 * 60 * 1000;

  function getAuthUserId() {
    const meta = document.querySelector('meta[name="lm-auth-user"]');
    return meta ? (meta.getAttribute('content') || '').trim() : '';
  }

  function getToken() {
    if (typeof window.getCsrfToken === 'function') {
      return window.getCsrfToken();
    }
    const meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.getAttribute('content') : '';
  }

  function generateUuidV4() {
    if (window.crypto && typeof window.crypto.randomUUID === 'function') {
      return window.crypto.randomUUID();
    }
    const bytes = new Uint8Array(16);
    window.crypto.getRandomValues(bytes);
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
  }

  function openDb() {
    return new Promise((resolve, reject) => {
      if (!('indexedDB' in window)) {
        reject(new Error('IndexedDB unavailable'));
        return;
      }
      const req = window.indexedDB.open(DB_NAME, DB_VERSION);
      req.onupgradeneeded = () => {
        const db = req.result;
        if (!db.objectStoreNames.contains(STORE_NAME)) {
          db.createObjectStore(STORE_NAME, { keyPath: 'client_mutation_id' });
        }
      };
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error);
    });
  }

  async function withStore(mode, fn) {
    const db = await openDb();
    return new Promise((resolve, reject) => {
      const tx = db.transaction(STORE_NAME, mode);
      const store = tx.objectStore(STORE_NAME);
      const res = fn(store);
      tx.oncomplete = () => resolve(res && 'result' in res ? res.result : res);
      tx.onerror = () => reject(tx.error);
    });
  }

  async function clearQueue() {
    if (!('indexedDB' in window)) return;
    await withStore('readwrite', (store) => store.clear());
  }

  async function getAllItems() {
    if (!('indexedDB' in window)) return [];
    const items = await withStore('readonly', (store) => store.getAll());
    return Array.isArray(items) ? items : [];
  }

  async function enforceUserAndTtlIsolation() {
    const currentUserId = getAuthUserId();
    if (!currentUserId) {
      await clearQueue();
      return [];
    }
    const items = await getAllItems();
    const now = Date.now();
    const staleIds = [];
    const valid = [];

    for (const item of items) {
      const age = now - (item.queued_epoch_ms || now);
      if (item.ownerUserId !== currentUserId || age > MAX_AGE_MS) {
        staleIds.push(item.client_mutation_id);
      } else {
        valid.push(item);
      }
    }

    if (staleIds.length > 0) {
      await withStore('readwrite', (store) => {
        staleIds.forEach((id) => store.delete(id));
      });
    }
    return valid;
  }

  async function enqueueMutation(actionType, payload) {
    const currentUserId = getAuthUserId();
    if (!currentUserId) {
      throw new Error('Authentication required before queuing offline changes.');
    }
    const record = {
      client_mutation_id: generateUuidV4(),
      ownerUserId: currentUserId,
      action_type: actionType,
      payload: payload || {},
      queued_at: new Date().toISOString(),
      queued_epoch_ms: Date.now(),
      retries: 0,
    };
    await withStore('readwrite', (store) => store.put(record));
    window.dispatchEvent(new CustomEvent('lm:offline-queue-updated'));
    return record;
  }

  async function removeIds(ids) {
    if (!ids.length) return;
    await withStore('readwrite', (store) => {
      ids.forEach((id) => store.delete(id));
    });
  }

  async function syncNow() {
    const currentUserId = getAuthUserId();
    if (!currentUserId || !navigator.onLine) {
      return { ok: false, skipped: true };
    }
    const pending = await enforceUserAndTtlIsolation();
    if (!pending.length) {
      window.dispatchEvent(new CustomEvent('lm:offline-queue-updated'));
      return { ok: true, applied_count: 0, results: [] };
    }

    const batch = pending.slice(0, 25).map((item) => ({
      client_mutation_id: item.client_mutation_id,
      action_type: item.action_type,
      payload: item.payload,
      queued_at: item.queued_at,
    }));

    const resp = await fetch('/pwa/api/sync/', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRFToken': getToken(),
      },
      credentials: 'same-origin',
      body: JSON.stringify({ items: batch }),
    });

    if (!resp.ok) {
      return { ok: false, status: resp.status };
    }

    const data = await resp.json();
    const resolvedStatuses = new Set(['applied', 'duplicate_ignored', 'conflict', 'expired']);
    const doneIds = (data.results || [])
      .filter((r) => r.client_mutation_id && resolvedStatuses.has(r.status))
      .map((r) => r.client_mutation_id);

    await removeIds(doneIds);
    window.dispatchEvent(new CustomEvent('lm:offline-queue-updated', { detail: data }));
    return data;
  }

  window.LifeManagerOffline = {
    enqueueMutation,
    syncNow,
    clearQueue,
    getPendingCount: async () => (await enforceUserAndTtlIsolation()).length,
    supportsBackgroundSync: () => 'serviceWorker' in navigator && 'SyncManager' in window,
  };

  document.addEventListener('DOMContentLoaded', () => {
    enforceUserAndTtlIsolation()
      .then((valid) => {
        if (valid.length && navigator.onLine && getAuthUserId()) {
          return syncNow();
        }
        return undefined;
      })
      .catch(() => {});

    document.querySelectorAll('a[href*="/accounts/logout"], form[action*="/accounts/logout"]').forEach((el) => {
      const eventName = el.tagName === 'FORM' ? 'submit' : 'click';
      el.addEventListener(eventName, () => {
        clearQueue().catch(() => {});
      });
    });
  });

  window.addEventListener('online', () => {
    syncNow().catch(() => {});
  });
})();
