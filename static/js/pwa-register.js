/**
 * Registers the root Service Worker (/sw.js) for static shell assets and Web Push notifications.
 */
(function () {
  'use strict';

  document.addEventListener('DOMContentLoaded', () => {
    if ('serviceWorker' in navigator) {
      navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(() => {});
    }
  });
})();
