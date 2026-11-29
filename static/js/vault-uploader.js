/**
 * Private Document Vault - Client Upload Pre-Validation & Honest XHR Progress
 * Never touches Cloudinary credentials directly; uploads strictly via Django views.
 */
document.addEventListener('DOMContentLoaded', () => {
  const form = document.getElementById('vault-upload-form');
  if (!form) return;

  const dropzone = document.getElementById('vault-dropzone');
  const fileInput = document.getElementById('vault-file-input');
  const queueList = document.getElementById('vault-upload-queue');
  const submitBtn = document.getElementById('vault-upload-submit');
  const folderSelect = document.getElementById('vault-folder-select');

  const maxBytes = parseInt(form.dataset.maxBytes || '26214400', 10);
  const allowedExts = new Set(
    (form.dataset.allowedExtensions || '')
      .split(',')
      .map((s) => s.trim().toLowerCase())
      .filter(Boolean)
  );

  let selectedFiles = [];

  function formatBytes(bytes) {
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1048576) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / 1048576).toFixed(1)} MB`;
  }

  function validateClientFile(file) {
    if (!file || file.size <= 0) {
      return 'Empty (0-byte) files cannot be uploaded.';
    }
    if (file.size > maxBytes) {
      return `Exceeds maximum size (${formatBytes(maxBytes)}).`;
    }
    const parts = (file.name || '').split('.');
    const ext = parts.length > 1 ? parts.pop().toLowerCase() : '';
    if (!ext || !allowedExts.has(ext)) {
      return `File type '.${ext || 'unknown'}' is not allowed.`;
    }
    return null;
  }

  function renderQueue() {
    if (!queueList) return;
    queueList.innerHTML = '';
    if (selectedFiles.length === 0) {
      submitBtn.disabled = false;
      return;
    }

    let validCount = 0;
    selectedFiles.forEach((entry, idx) => {
      const row = document.createElement('div');
      row.className = 'mini-row';
      row.dataset.index = String(idx);

      const left = document.createElement('div');
      left.style.minWidth = '0';
      left.style.flex = '1 1 220px';

      const title = document.createElement('div');
      title.className = 'font-semibold text-sm';
      title.style.overflowWrap = 'anywhere';
      title.textContent = entry.file.name;

      const meta = document.createElement('div');
      meta.className = entry.clientError ? 'form-error' : 'text-xs text-muted';
      meta.textContent = entry.clientError
        ? `${formatBytes(entry.file.size)} — ${entry.clientError}`
        : `${formatBytes(entry.file.size)} — ${entry.statusText || 'Ready to upload'}`;

      const progressWrap = document.createElement('div');
      progressWrap.className = 'progress-track';
      progressWrap.style.marginTop = '0.45rem';
      progressWrap.style.display = entry.showProgress ? 'block' : 'none';

      const progressFill = document.createElement('div');
      progressFill.className = entry.indeterminate
        ? 'progress-fill progress-fill-indeterminate'
        : (entry.done ? 'progress-fill progress-fill-success' : 'progress-fill');
      if (!entry.indeterminate) {
        progressFill.style.width = `${entry.percent || 0}%`;
      }
      progressWrap.appendChild(progressFill);

      left.appendChild(title);
      left.appendChild(meta);
      left.appendChild(progressWrap);

      const right = document.createElement('div');
      right.className = 'flex items-center gap-2';
      const badge = document.createElement('span');
      if (entry.clientError || entry.serverError) {
        badge.className = 'badge badge-danger';
        badge.textContent = 'Rejected';
      } else if (entry.done) {
        badge.className = 'badge badge-success';
        badge.textContent = 'Uploaded';
      } else if (entry.uploading) {
        badge.className = 'badge badge-primary';
        badge.textContent = entry.indeterminate ? 'Securing' : `${entry.percent || 0}%`;
      } else {
        badge.className = 'badge badge-secondary';
        badge.textContent = 'Queued';
        validCount += 1;
      }
      right.appendChild(badge);

      row.appendChild(left);
      row.appendChild(right);
      queueList.appendChild(row);
    });

    submitBtn.disabled = validCount === 0;
  }

  function setFiles(fileList) {
    selectedFiles = Array.from(fileList || []).map((file) => ({
      file,
      clientError: validateClientFile(file),
      serverError: null,
      statusText: '',
      percent: 0,
      indeterminate: false,
      showProgress: false,
      uploading: false,
      done: false,
    }));
    renderQueue();
  }

  if (fileInput) {
    fileInput.addEventListener('change', (e) => setFiles(e.target.files));
  }

  if (dropzone && fileInput) {
    dropzone.addEventListener('click', (e) => {
      if (e.target !== fileInput) fileInput.click();
    });
    dropzone.addEventListener('dragover', (e) => {
      e.preventDefault();
      dropzone.classList.add('is-dragover');
    });
    dropzone.addEventListener('dragleave', () => dropzone.classList.remove('is-dragover'));
    dropzone.addEventListener('drop', (e) => {
      e.preventDefault();
      dropzone.classList.remove('is-dragover');
      if (e.dataTransfer && e.dataTransfer.files) {
        setFiles(e.dataTransfer.files);
      }
    });
  }

  function uploadSingleFile(entry, csrfToken, folderId) {
    return new Promise((resolve) => {
      const fd = new FormData();
      fd.append('files', entry.file);
      if (folderId) fd.append('folder', folderId);

      const xhr = new XMLHttpRequest();
      xhr.open('POST', form.action, true);
      xhr.setRequestHeader('Accept', 'application/json');
      xhr.setRequestHeader('X-Requested-With', 'XMLHttpRequest');
      if (csrfToken) xhr.setRequestHeader('X-CSRFToken', csrfToken);

      entry.uploading = true;
      entry.showProgress = true;
      entry.statusText = 'Uploading to server...';
      renderQueue();

      xhr.upload.addEventListener('progress', (evt) => {
        if (evt.lengthComputable && evt.total > 0) {
          const pct = Math.min(100, Math.round((evt.loaded / evt.total) * 100));
          entry.percent = pct;
          if (pct >= 100) {
            entry.indeterminate = true;
            entry.statusText = 'Verifying and transferring to private cloud storage...';
          } else {
            entry.statusText = `Uploading ${pct}%`;
          }
          renderQueue();
        }
      });

      xhr.onload = () => {
        entry.uploading = false;
        entry.indeterminate = false;
        try {
          const data = JSON.parse(xhr.responseText || '{}');
          if (xhr.status >= 200 && xhr.status < 300 && data.uploaded && data.uploaded.length > 0) {
            entry.done = true;
            entry.percent = 100;
            entry.statusText = 'Stored safely (authenticated delivery)';
            resolve({ ok: true, redirectUrl: data.redirect_url });
          } else {
            const errMsg = (data.errors && data.errors[0]) || 'Upload failed validation or remote storage.';
            entry.serverError = errMsg;
            entry.clientError = errMsg;
            resolve({ ok: false });
          }
        } catch (err) {
          entry.serverError = 'Unexpected server response.';
          entry.clientError = entry.serverError;
          resolve({ ok: false });
        }
        renderQueue();
      };

      xhr.onerror = () => {
        entry.uploading = false;
        entry.indeterminate = false;
        entry.serverError = 'Network error during upload.';
        entry.clientError = entry.serverError;
        renderQueue();
        resolve({ ok: false });
      };

      xhr.send(fd);
    });
  }

  form.addEventListener('submit', async (e) => {
    const validEntries = selectedFiles.filter((item) => !item.clientError && !item.done);
    if (validEntries.length === 0) return;

    e.preventDefault();
    submitBtn.disabled = true;
    const csrfToken = typeof getCsrfToken === 'function' ? getCsrfToken() : null;
    const folderId = folderSelect ? folderSelect.value : '';

    let allOk = true;
    let lastRedirect = null;
    for (const entry of validEntries) {
      const res = await uploadSingleFile(entry, csrfToken, folderId);
      if (!res.ok) {
        allOk = false;
      } else if (res.redirectUrl) {
        lastRedirect = res.redirectUrl;
      }
    }

    if (allOk && lastRedirect) {
      window.location.href = lastRedirect;
    } else {
      submitBtn.disabled = false;
    }
  });
});
