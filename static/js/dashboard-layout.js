/**
 * Customizable Modular Dashboard Layout Controller
 * Handles Edit Mode, keyboard/click reorder, HTML5 drag-and-drop reorder,
 * grid width resizing (6/12), widget show/hide toggles, Save, and Reset Defaults.
 */
(function () {
  'use strict';

  function getToken() {
    if (typeof window.getCsrfToken === 'function') {
      return window.getCsrfToken();
    }
    const meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.getAttribute('content') : '';
  }

  document.addEventListener('DOMContentLoaded', () => {
    const workspace = document.getElementById('dashboard-workspace');
    const grid = document.getElementById('dashboard-grid');
    if (!workspace || !grid) return;

    const editBtn = document.getElementById('dashboard-edit-toggle');
    const saveBtn = document.getElementById('dashboard-save-btn');
    const cancelBtn = document.getElementById('dashboard-cancel-btn');
    const resetBtn = document.getElementById('dashboard-reset-btn');
    const liveStatus = document.getElementById('dashboard-live-status');
    const layoutScript = document.getElementById('dashboard-layout-data');

    let savedState = layoutScript ? JSON.parse(layoutScript.textContent) : { version: 1, widgets: [] };
    let isEditing = false;
    let draggedCard = null;

    function announce(msg) {
      if (liveStatus) {
        liveStatus.textContent = msg;
      }
    }

    function getCards() {
      return Array.from(grid.querySelectorAll('.dash-widget'));
    }

    function syncVisibilityControls() {
      const cards = getCards();
      cards.forEach((card) => {
        const key = card.getAttribute('data-widget-key');
        const visible = card.getAttribute('data-visible') !== 'false';
        const width = card.getAttribute('data-width') || '6';
        card.classList.toggle('is-hidden-widget', !visible);

        const resizeBtn = card.querySelector('.dash-resize-btn');
        if (resizeBtn) {
          resizeBtn.textContent = width === '12' ? 'Full (12) -> Half (6)' : 'Half (6) -> Full (12)';
          resizeBtn.setAttribute('aria-label', `Toggle width for ${key}, currently ${width} columns`);
        }

        const hideBtn = card.querySelector('.dash-hide-btn');
        if (hideBtn) {
          hideBtn.textContent = visible ? 'Hide' : 'Show';
          hideBtn.setAttribute('aria-pressed', visible ? 'false' : 'true');
        }

        const drawerToggle = workspace.querySelector(`input[data-widget-toggle="${key}"]`);
        if (drawerToggle) {
          drawerToggle.checked = visible;
        }
      });
    }

    function collectLayoutPayload() {
      const widgets = getCards().map((card, index) => {
        const key = card.getAttribute('data-widget-key');
        const visible = card.getAttribute('data-visible') !== 'false';
        const widthVal = parseInt(card.getAttribute('data-width') || '6', 10);
        return {
          key: key,
          visible: visible,
          width: widthVal === 12 ? 12 : 6,
          order: index,
        };
      });
      return { version: 1, widgets: widgets };
    }

    function applyStateToDom(state) {
      if (!state || !Array.isArray(state.widgets)) return;
      const byKey = new Map();
      getCards().forEach((c) => byKey.set(c.getAttribute('data-widget-key'), c));

      const sorted = [...state.widgets].sort((a, b) => (a.order ?? 0) - (b.order ?? 0));
      sorted.forEach((entry) => {
        const card = byKey.get(entry.key);
        if (!card) return;
        card.setAttribute('data-visible', entry.visible ? 'true' : 'false');
        card.setAttribute('data-width', String(entry.width === 12 ? 12 : 6));
        grid.appendChild(card);
      });
      syncVisibilityControls();
    }

    function setEditMode(active) {
      isEditing = active;
      workspace.classList.toggle('is-editing', active);
      getCards().forEach((card) => {
        card.setAttribute('draggable', active ? 'true' : 'false');
      });
      if (editBtn) {
        editBtn.setAttribute('aria-expanded', active ? 'true' : 'false');
      }
      if (active) {
        announce('Dashboard edit mode enabled. Reorder, resize, or hide widgets, then save layout.');
      } else {
        announce('Dashboard view mode active.');
      }
    }

    function moveCard(card, direction) {
      const cards = getCards();
      const idx = cards.indexOf(card);
      if (idx === -1) return;
      if (direction === 'up' && idx > 0) {
        grid.insertBefore(card, cards[idx - 1]);
        announce(`Moved ${card.getAttribute('data-widget-title')} up.`);
      } else if (direction === 'down' && idx < cards.length - 1) {
        grid.insertBefore(cards[idx + 1], card);
        announce(`Moved ${card.getAttribute('data-widget-title')} down.`);
      }
    }

    editBtn?.addEventListener('click', () => setEditMode(true));

    cancelBtn?.addEventListener('click', () => {
      applyStateToDom(savedState);
      setEditMode(false);
      announce('Unsaved layout edits discarded.');
    });

    grid.addEventListener('click', (e) => {
      if (!isEditing) return;
      const upBtn = e.target.closest('.dash-move-up');
      const downBtn = e.target.closest('.dash-move-down');
      const resizeBtn = e.target.closest('.dash-resize-btn');
      const hideBtn = e.target.closest('.dash-hide-btn');
      const card = e.target.closest('.dash-widget');
      if (!card) return;

      if (upBtn) {
        moveCard(card, 'up');
      } else if (downBtn) {
        moveCard(card, 'down');
      } else if (resizeBtn) {
        const nextWidth = card.getAttribute('data-width') === '12' ? '6' : '12';
        card.setAttribute('data-width', nextWidth);
        syncVisibilityControls();
        announce(`Resized ${card.getAttribute('data-widget-title')} to ${nextWidth} columns.`);
      } else if (hideBtn) {
        const nextVisible = card.getAttribute('data-visible') === 'false';
        card.setAttribute('data-visible', nextVisible ? 'true' : 'false');
        syncVisibilityControls();
        announce(`${nextVisible ? 'Shown' : 'Hidden'} ${card.getAttribute('data-widget-title')}.`);
      }
    });

    workspace.addEventListener('change', (e) => {
      const toggle = e.target.closest('input[data-widget-toggle]');
      if (!toggle) return;
      const key = toggle.getAttribute('data-widget-toggle');
      const card = grid.querySelector(`.dash-widget[data-widget-key="${key}"]`);
      if (!card) return;
      card.setAttribute('data-visible', toggle.checked ? 'true' : 'false');
      syncVisibilityControls();
    });

    // HTML5 Drag-and-Drop reordering inside Edit Mode
    grid.addEventListener('dragstart', (e) => {
      if (!isEditing) return;
      const card = e.target.closest('.dash-widget');
      if (!card) return;
      draggedCard = card;
      card.classList.add('is-dragging');
      if (e.dataTransfer) {
        e.dataTransfer.effectAllowed = 'move';
        e.dataTransfer.setData('text/plain', card.getAttribute('data-widget-key') || '');
      }
    });

    grid.addEventListener('dragover', (e) => {
      if (!isEditing || !draggedCard) return;
      const target = e.target.closest('.dash-widget');
      if (!target || target === draggedCard) return;
      e.preventDefault();
      getCards().forEach((c) => c.classList.remove('is-drop-target'));
      target.classList.add('is-drop-target');
    });

    grid.addEventListener('drop', (e) => {
      if (!isEditing || !draggedCard) return;
      const target = e.target.closest('.dash-widget');
      e.preventDefault();
      getCards().forEach((c) => c.classList.remove('is-drop-target'));
      if (!target || target === draggedCard) return;
      const cards = getCards();
      const draggedIdx = cards.indexOf(draggedCard);
      const targetIdx = cards.indexOf(target);
      if (draggedIdx < targetIdx) {
        grid.insertBefore(draggedCard, target.nextSibling);
      } else {
        grid.insertBefore(draggedCard, target);
      }
      announce(`Reordered ${draggedCard.getAttribute('data-widget-title')}.`);
    });

    grid.addEventListener('dragend', () => {
      getCards().forEach((c) => c.classList.remove('is-dragging', 'is-drop-target'));
      draggedCard = null;
    });

    saveBtn?.addEventListener('click', async () => {
      const saveUrl = workspace.getAttribute('data-save-url');
      if (!saveUrl) return;
      saveBtn.disabled = true;
      try {
        const payload = collectLayoutPayload();
        const resp = await fetch(saveUrl, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'X-CSRFToken': getToken(),
          },
          credentials: 'same-origin',
          body: JSON.stringify(payload),
        });
        const data = await resp.json();
        if (!resp.ok || !data.ok) {
          announce(data.error || 'Could not save dashboard layout.');
          return;
        }
        savedState = data.layout;
        applyStateToDom(savedState);
        setEditMode(false);
        announce('Dashboard layout saved.');
      } catch (_err) {
        announce('Network error saving dashboard layout.');
      } finally {
        saveBtn.disabled = false;
      }
    });

    resetBtn?.addEventListener('click', async () => {
      const resetUrl = workspace.getAttribute('data-reset-url');
      if (!resetUrl) return;
      resetBtn.disabled = true;
      try {
        const resp = await fetch(resetUrl, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'X-CSRFToken': getToken(),
          },
          credentials: 'same-origin',
          body: '{}',
        });
        const data = await resp.json();
        if (!resp.ok || !data.ok) {
          announce(data.error || 'Could not reset dashboard layout.');
          return;
        }
        savedState = data.layout;
        applyStateToDom(savedState);
        setEditMode(false);
        announce('Dashboard layout restored to defaults.');
      } catch (_err) {
        announce('Network error resetting dashboard layout.');
      } finally {
        resetBtn.disabled = false;
      }
    });

    syncVisibilityControls();
  });
})();
