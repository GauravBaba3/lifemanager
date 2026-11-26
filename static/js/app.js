/**
 * Personal Life Management System - Core Client Application Logic
 */

document.addEventListener('DOMContentLoaded', () => {
  initThemeEngine();
  initMobileNavigation();
  initMessageAutoDismiss();
  initQuickActionsModal();
  initGlobalTimerClock();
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
    const csrfToken = getCookie('csrftoken');
    if (csrfToken) {
      fetch('/accounts/api/theme-toggle/', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-CSRFToken': csrfToken
        },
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
}

/**
 * Helper: Read cookie value by name (for CSRF)
 */
function getCookie(name) {
  let cookieValue = null;
  if (document.cookie && document.cookie !== '') {
    const cookies = document.cookie.split(';');
    for (let i = 0; i < cookies.length; i++) {
      const cookie = cookies[i].trim();
      if (cookie.substring(0, name.length + 1) === (name + '=')) {
        cookieValue = decodeURIComponent(cookie.substring(name.length + 1));
        break;
      }
    }
  }
  return cookieValue;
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
