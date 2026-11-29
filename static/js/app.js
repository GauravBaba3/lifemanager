/**
 * Personal Life Management System - Core Client Application Logic
 */

document.addEventListener('DOMContentLoaded', () => {
  initThemeEngine();
  initMobileNavigation();
  initMessageAutoDismiss();
  initQuickActionsModal();
  initGlobalTimerClock();
  initEventNotifications();
});

/**
 * 1. Theme Engine: Light, Dark & System Preference Handling
 */
function initThemeEngine() {
  const themeToggleBtns = document.querySelectorAll('[data-action="toggle-theme"]');
  const htmlRoot = document.documentElement;

  // Retrieve current active theme
  function getActiveTheme() {
    return htmlRoot.getAttribute('data-theme') || 'system';
  }

  // Update theme UI and persist to server
  function setTheme(theme) {
    htmlRoot.classList.add('theme-switching');
    htmlRoot.setAttribute('data-theme', theme);
    void htmlRoot.offsetHeight;
    htmlRoot.classList.remove('theme-switching');
    localStorage.setItem('life_manager_theme', theme);

    // If user is authenticated, persist to server
    const csrfToken = getCsrfToken();
    if (csrfToken) {
      fetch('/accounts/api/theme-toggle/', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-CSRFToken': csrfToken
        },
        credentials: 'same-origin',
        body: JSON.stringify({ theme: theme })
      }).catch(err => console.debug('Theme sync error:', err));
    }
  }

  themeToggleBtns.forEach(btn => {
    btn.addEventListener('click', (e) => {
      e.preventDefault();
      const current = getActiveTheme();
      const prefersDark = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches;
      const isCurrentlyDark = current === 'dark' || (current === 'system' && prefersDark);
      setTheme(isCurrentlyDark ? 'light' : 'dark');
    });
  });
}

/**
 * 2. Responsive Mobile Navigation & Sidebar Drawer
 */
function initMobileNavigation() {
  const sidebar = document.getElementById('app-sidebar');
  const backdrop = document.getElementById('mobile-drawer-backdrop');
  const menuToggle = document.getElementById('mobile-menu-toggle');
  const closeSidebarBtn = document.getElementById('sidebar-close-btn');

  function openSidebar() {
    if (sidebar && backdrop) {
      sidebar.classList.add('open');
      backdrop.classList.add('active');
      document.body.style.overflow = 'hidden';
    }
  }

  function closeSidebar() {
    if (sidebar && backdrop) {
      sidebar.classList.remove('open');
      backdrop.classList.remove('active');
      document.body.style.overflow = '';
    }
  }

  if (menuToggle) {
    menuToggle.addEventListener('click', openSidebar);
  }

  if (backdrop) {
    backdrop.addEventListener('click', closeSidebar);
  }

  if (closeSidebarBtn) {
    closeSidebarBtn.addEventListener('click', closeSidebar);
  }

  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') closeSidebar();
  });
}

/**
 * 3. Alert / Toast Flash Message Auto-Dismissal
 */
function initMessageAutoDismiss() {
  const alerts = document.querySelectorAll('.alert-dismissible');
  alerts.forEach(alert => {
    // Auto dismiss after 5 seconds
    setTimeout(() => {
      alert.style.opacity = '0';
      alert.style.transform = 'translateY(-10px)';
      alert.style.transition = 'all 300ms ease';
      setTimeout(() => alert.remove(), 300);
    }, 5000);

    // Close button click
    const closeBtn = alert.querySelector('.alert-close');
    if (closeBtn) {
      closeBtn.addEventListener('click', () => {
        alert.remove();
      });
    }
  });
}

/**
 * 4. Quick Actions Universal Modal
 */
function initQuickActionsModal() {
  const modal = document.getElementById('quick-actions-modal');
  const trigger = document.getElementById('quick-actions-trigger');
  const closeBtn = document.getElementById('quick-actions-close');

  if (!modal) return;

  function openModal() {
    modal.style.display = 'flex';
  }

  function closeModal() {
    modal.style.display = 'none';
  }

  if (trigger) {
    trigger.addEventListener('click', (e) => {
      e.preventDefault();
      openModal();
    });
  }

  if (closeBtn) {
    closeBtn.addEventListener('click', closeModal);
  }

  modal.addEventListener('click', (e) => {
    if (e.target === modal) {
      closeModal();
    }
  });

  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && modal.style.display === 'flex') {
      closeModal();
      if (trigger) trigger.focus();
    }
  });
}

/**
 * Helper: Read masked CSRF token from meta tag (compatible with CSRF_COOKIE_HTTPONLY = True)
 */
function getCsrfToken() {
  const meta = document.querySelector('meta[name="csrf-token"]');
  const metaToken = meta ? (meta.getAttribute('content') || '').trim() : '';
  if (metaToken && metaToken !== 'NOTPROVIDED' && metaToken !== 'undefined' && metaToken !== 'null') {
    return metaToken;
  }
  const input = document.querySelector('input[name="csrfmiddlewaretoken"]');
  const inputToken = input ? (input.value || '').trim() : '';
  if (inputToken && inputToken !== 'NOTPROVIDED' && inputToken !== 'undefined' && inputToken !== 'null') {
    return inputToken;
  }
  return null;
}

/**
 * 5. Authoritative Server-Synchronized Live Timer Ticker & Milestone Web Notification
 */
function formatTimerDuration(totalSeconds, paddedClock) {
  const safe = Math.max(0, Math.floor(totalSeconds || 0));
  const hours = Math.floor(safe / 3600);
  const mins = Math.floor((safe % 3600) / 60);
  const secs = safe % 60;
  const pad = (n) => String(n).padStart(2, '0');
  if (paddedClock) {
    return `${pad(hours)}:${pad(mins)}:${pad(secs)}`;
  }
  if (hours > 0) return `${hours}h ${pad(mins)}m ${pad(secs)}s`;
  if (mins > 0) return `${mins}m ${pad(secs)}s`;
  return `${secs}s`;
}

function initGlobalTimerClock() {
  const dataEl = document.getElementById('global-timer-state');
  if (!dataEl) return;

  let state = null;
  try {
    state = JSON.parse(dataEl.textContent);
  } catch (e) {
    return;
  }
  if (!state) return;

  let serverOffsetMs = state.server_now_epoch_ms ? (state.server_now_epoch_ms - Date.now()) : 0;

  function computeElapsedSeconds() {
    if (!state || !state.has_timer) return 0;
    if (state.status === 'RUNNING' && state.last_resumed_epoch_ms) {
      const serverNow = Date.now() + serverOffsetMs;
      const deltaSec = Math.max(0, Math.floor((serverNow - state.last_resumed_epoch_ms) / 1000));
      return (state.accumulated_seconds || 0) + deltaSec;
    }
    return state.accumulated_seconds || 0;
  }

  function checkMilestoneNotification(elapsedSec) {
    if (!state || !state.has_timer || state.status !== 'RUNNING') return;
    if (!window.TIMER_BROWSER_NOTIFICATIONS || !state.threshold_seconds) return;
    if (!('Notification' in window) || Notification.permission !== 'granted') return;
    if (elapsedSec < state.threshold_seconds) return;

    const dedupKey = 'timer_threshold_notified_' + state.session_id + '_' + state.threshold_minutes;
    if (localStorage.getItem(dedupKey)) return;

    localStorage.setItem(dedupKey, '1');
    try {
      new Notification('Timer Milestone Reached', {
        body: `${state.target_title} reached ${state.threshold_minutes} min.`,
        tag: 'timer-' + state.session_id
      });
    } catch (err) {
      console.debug('Notification skipped:', err);
    }
  }

  function renderClock() {
    if (!state || !state.has_timer) return;
    const elapsed = computeElapsedSeconds();
    document.querySelectorAll('[data-timer-clock]').forEach((el) => {
      const mode = el.getAttribute('data-timer-clock');
      el.textContent = formatTimerDuration(elapsed, mode === 'workspace');
    });
    checkMilestoneNotification(elapsed);
  }

  async function resyncWithServer() {
    try {
      const resp = await fetch('/time/api/status/', {
        headers: { 'Accept': 'application/json' },
        credentials: 'same-origin'
      });
      if (!resp.ok) return;
      const fresh = await resp.json();
      state = fresh;
      serverOffsetMs = fresh.server_now_epoch_ms ? (fresh.server_now_epoch_ms - Date.now()) : 0;
      renderClock();
    } catch (err) {
      console.debug('Timer resync skipped:', err);
    }
  }

  renderClock();
  if (state.has_timer && state.status === 'RUNNING') {
    setInterval(renderClock, 1000);
  }

  // Re-synchronize cleanly after device sleep, tab backgrounding, or window focus
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && state && state.has_timer) {
      resyncWithServer();
    }
  });
}

/**
 * 6. Events & Reminders: In-App Notification Bell + Deduplicated Active-Tab Browser Alerts
 */
function initEventNotifications() {
  const trigger = document.getElementById('header-notif-trigger');
  const dropdown = document.getElementById('header-notif-dropdown');
  const badge = document.getElementById('header-notif-badge');
  const listEl = document.getElementById('header-notif-list');
  const wrapper = document.getElementById('header-notif-wrapper');

  if (!trigger || !dropdown) return;

  function updateBadge(count) {
    if (!badge) return;
    const safeCount = Math.max(0, Number(count || 0));
    badge.textContent = String(safeCount);
    badge.style.display = safeCount > 0 ? 'inline-flex' : 'none';
  }

  function dispatchBrowserNotifications(items) {
    if (!Array.isArray(items) || !items.length) return;
    if (!window.TIMER_BROWSER_NOTIFICATIONS) return;
    if (!('Notification' in window) || Notification.permission !== 'granted') return;

    const csrfToken = getCsrfToken();
    items.forEach((item) => {
      if (!item || !item.id || !item.should_notify_browser) return;
      const dedupKey = 'event_rem_notified_' + item.id;
      if (localStorage.getItem(dedupKey)) return;

      localStorage.setItem(dedupKey, '1');
      try {
        const n = new Notification(item.title || 'Event Reminder', {
          body: item.body || '',
          tag: 'event-rem-' + item.id,
          renotify: false,
        });
        n.onclick = () => {
          window.focus();
          if (item.url) window.location.href = item.url;
        };
      } catch (err) {
        console.debug('Event browser notification skipped:', err);
      }

      if (item.notified_url && csrfToken) {
        fetch(item.notified_url, {
          method: 'POST',
          headers: { 'X-CSRFToken': csrfToken, 'Accept': 'application/json' },
          credentials: 'same-origin',
          keepalive: true,
        }).catch(() => {});
      }
    });
  }

  function renderDropdownList(items) {
    if (!listEl) return;
    listEl.textContent = '';
    if (!items || !items.length) {
      const emptyDiv = document.createElement('div');
      emptyDiv.className = 'text-xs text-muted empty-state';
      emptyDiv.id = 'header-notif-empty';
      emptyDiv.style.padding = '0.75rem 0.25rem';
      emptyDiv.textContent = 'No unread due reminders right now.';
      listEl.appendChild(emptyDiv);
      return;
    }

    items.slice(0, 6).forEach((item) => {
      const row = document.createElement('div');
      row.className = 'header-notif-item';
      row.setAttribute('data-reminder-id', item.id);

      const link = document.createElement('a');
      link.href = item.url || '/events/notifications/';
      link.className = 'header-notif-link';

      const titleDiv = document.createElement('div');
      titleDiv.className = 'header-notif-item-title';
      titleDiv.textContent = item.title || 'Reminder';

      const bodyDiv = document.createElement('div');
      bodyDiv.className = 'text-xs text-muted';
      bodyDiv.textContent = item.body || '';

      link.appendChild(titleDiv);
      link.appendChild(bodyDiv);

      const ackBtn = document.createElement('button');
      ackBtn.type = 'button';
      ackBtn.className = 'btn btn-secondary btn-sm header-notif-ack-btn';
      ackBtn.setAttribute('data-ack-url', item.ack_url);
      ackBtn.setAttribute('data-reminder-id', item.id);
      ackBtn.title = 'Mark read';
      ackBtn.setAttribute('aria-label', 'Mark read');
      ackBtn.innerHTML = '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="20 6 9 17 4 12"></polyline></svg>';

      row.appendChild(link);
      row.appendChild(ackBtn);
      listEl.appendChild(row);
    });
  }

  async function pollDueReminders() {
    try {
      const resp = await fetch('/events/api/notifications/poll/', {
        headers: { 'Accept': 'application/json' },
        credentials: 'same-origin',
      });
      if (!resp.ok) return;
      const data = await resp.json();
      updateBadge(data.unread_count);
      renderDropdownList(data.due_items || []);
      dispatchBrowserNotifications(data.due_items || []);
    } catch (err) {
      console.debug('Reminder poll skipped:', err);
    }
  }

  trigger.addEventListener('click', (e) => {
    e.preventDefault();
    e.stopPropagation();
    const isOpen = dropdown.style.display === 'block';
    dropdown.style.display = isOpen ? 'none' : 'block';
    trigger.setAttribute('aria-expanded', String(!isOpen));
  });

  document.addEventListener('click', (e) => {
    if (wrapper && !wrapper.contains(e.target)) {
      dropdown.style.display = 'none';
      trigger.setAttribute('aria-expanded', 'false');
    }
  });

  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      dropdown.style.display = 'none';
      trigger.setAttribute('aria-expanded', 'false');
    }
  });

  if (listEl) {
    listEl.addEventListener('click', async (e) => {
      const btn = e.target.closest('.header-notif-ack-btn');
      if (!btn) return;
      e.preventDefault();
      e.stopPropagation();
      const ackUrl = btn.getAttribute('data-ack-url');
      const csrfToken = getCsrfToken();
      if (!ackUrl || !csrfToken) return;
      try {
        const resp = await fetch(ackUrl, {
          method: 'POST',
          headers: { 'X-CSRFToken': csrfToken, 'Accept': 'application/json' },
          credentials: 'same-origin',
        });
        if (!resp.ok) return;
        const data = await resp.json();
        const itemEl = btn.closest('.header-notif-item');
        if (itemEl) itemEl.remove();
        updateBadge(data.unread_count);
        if (!listEl.querySelector('.header-notif-item')) {
          renderDropdownList([]);
        }
      } catch (err) {
        console.debug('Reminder ack failed:', err);
      }
    });
  }

  // Initial deduplicated alert dispatch from server-rendered state
  const dataEl = document.getElementById('global-due-reminders');
  if (dataEl) {
    try {
      const initialItems = JSON.parse(dataEl.textContent);
      dispatchBrowserNotifications(initialItems);
    } catch (err) {
      console.debug('Initial due reminders parse error:', err);
    }
  }

  // Gentle active-tab poll every 30s and immediate check when tab regains focus
  setInterval(() => {
    if (!document.hidden) pollDueReminders();
  }, 30000);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) pollDueReminders();
  });
}
