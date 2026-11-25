/**
 * Personal Life Management System - Core Client Application Logic
 */

document.addEventListener('DOMContentLoaded', () => {
  initThemeEngine();
  initMobileNavigation();
  initMessageAutoDismiss();
  initQuickActionsModal();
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
