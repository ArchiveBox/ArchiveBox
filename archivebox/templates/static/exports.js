const archiveFormats = new Set(['html_zip', 'wacz', 'html', 'replay']);
const labels = {html_zip: 'ZIP', wacz: 'WACZ', html: 'HTML', replay: 'ReplayWeb.page'};
const formatSize = bytes => {
  const unit = Math.min(4, Math.floor(Math.log2(Math.max(1, bytes)) / 10));
  return `${Number((bytes / (1024 ** unit)).toFixed(unit < 3 ? 0 : 1))} ${['B', 'KB', 'MB', 'GB', 'TB'][unit]}`;
};
const style = document.createElement('link');
style.rel = 'stylesheet';
style.href = new URL('exports.css', import.meta.url).href;
document.head.append(style);

window.archiveboxExportURL = link => {
  const format = link.dataset.exportFormat === 'rss_public' ? 'rss' : link.dataset.exportFormat;
  const url = new URL(link.dataset.exportRoute.replace('{format}', format), location.href);
  url.search = link.dataset.exportQuery;
  const menu = link.closest('[data-entry-filter]');
  if (menu?.dataset.entryValue && !url.searchParams.getAll(menu.dataset.entryFilter).includes(menu.dataset.entryValue)) {
    url.searchParams.append(menu.dataset.entryFilter, menu.dataset.entryValue);
  }
  return url.href;
};

// Populate anonymous export menus before the browser handles any item action.
function activateExportMenu(menu) {
  for (const link of menu.querySelectorAll('a[data-export-format]:not([href])')) {
    link.href = window.archiveboxExportURL(link);
  }
}
document.addEventListener('beforetoggle', event => {
  if (event.newState === 'open' && event.target.hasAttribute('popover')) activateExportMenu(event.target);
}, true);
// A menu can open while this deferred module is still loading. Older browsers
// reject this selector, which would also prevent export click handlers below.
if (CSS.supports('selector(:popover-open)')) {
  document.querySelectorAll('[popover]:popover-open').forEach(activateExportMenu);
}

async function jsonResponse(response) {
  if (!response.ok) {
    const type = response.headers.get('content-type') || '';
    throw new Error(type.startsWith('text/plain') ? await response.text() : `Export failed (${response.status})`);
  }
  return response.json();
}

export async function startSnapshotExport(url, {format, anchor, data = new FormData(), csrf = '', session = false, api = false} = {}) {
  if (!archiveFormats.has(format)) throw new Error('Unknown archive format');
  const menu = anchor.closest('[popover]');
  menu?.hidePopover?.();
  let notifications = document.getElementById('export-notifications');
  if (!notifications) {
    notifications = document.createElement('ul');
    notifications.id = 'export-notifications';
    // Django's message-list colors use !important and override export styling.
    notifications.setAttribute('aria-label', 'Export notifications');
    document.body.append(notifications);
  }
  const status = document.createElement('li');
  status.className = 'snapshot-export-status info';
  status.dataset.format = format;
  status.setAttribute('role', 'status');
  status.setAttribute('aria-live', 'polite');
  notifications.append(status);
  const text = document.createElement('span');
  text.className = 'export-notification-title';
  status.append(text);
  const ready = document.createElement('span');
  ready.className = 'export-notification-ready';
  ready.textContent = 'Download ready';
  ready.hidden = true;
  status.append(ready);
  const stop = document.createElement('button');
  stop.type = 'button';
  stop.textContent = 'Stop';
  stop.hidden = true;
  status.append(stop);
  const dismiss = document.createElement('button');
  dismiss.type = 'button';
  dismiss.className = 'export-notification-dismiss';
  dismiss.setAttribute('aria-label', 'Dismiss notification');
  dismiss.textContent = '×';
  dismiss.hidden = true;
  dismiss.addEventListener('click', () => status.remove());
  status.append(dismiss);
  const detail = document.createElement('p');
  detail.className = 'export-notification-detail export-notification-count';
  detail.textContent = 'This may take several minutes.';
  const progress = document.createElement('progress');
  progress.max = 1;
  progress.setAttribute('aria-label', `${labels[format]} export progress`);
  const elapsed = document.createElement('span');
  elapsed.className = 'export-notification-detail export-notification-elapsed';
  // Keep the clock out of the live region so screen readers do not announce
  // every second while a background export is preparing or copying files.
  elapsed.setAttribute('aria-live', 'off');
  const downloads = document.createElement('div');
  downloads.className = 'export-notification-actions';
  downloads.hidden = true;
  status.append(detail, progress, elapsed, downloads);
  let startedAt = performance.now();
  let timeout = 0;
  const updateElapsed = () => {
    const seconds = Math.floor((performance.now() - startedAt) / 1000);
    // Display the worker's enforced deadline only while it is still active.
    const total = timeout ? `${Math.floor(timeout / 3600)}:${String(Math.floor(timeout / 60) % 60).padStart(2, '0')}:${String(timeout % 60).padStart(2, '0')}` : '…';
    const finished = ['exited', 'failed'].includes(status.dataset.status);
    const duration = `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`;
    elapsed.textContent = finished ? `${duration}s` : `${duration} elapsed · Timeout: ${total}`;
    elapsed.setAttribute('aria-label', `${duration} elapsed${finished ? '' : ` · Timeout: ${total}`}`);
  };
  updateElapsed();
  let clock = setInterval(updateElapsed, 1000);
  let job;
  let pollAfter = 1000;
  let partNumber = 0;
  let stopping = false;
  const headers = {'Accept': 'application/json', ...(csrf ? {'X-CSRFToken': csrf} : {})};
  stop.addEventListener('click', async () => {
    stop.disabled = true;
    try {
      await jsonResponse(await fetch(job.cancel_url, {method: 'POST', headers, credentials: 'same-origin'}));
      stopping = true;
    } catch (error) {text.textContent = error.message; stop.disabled = false;}
  });
  text.textContent = `Preparing ${labels[format]} export…`;
  if (session) data.set('session', '1');
  try {
    job = await jsonResponse(await fetch(url, {method: 'POST', body: api ? JSON.stringify({}) : data, headers: api ? {...headers, 'Content-Type': 'application/json'} : headers, credentials: 'same-origin'}));
    while (true) {
      timeout = job.timeout || 0;
      const result = job.result || {};
      status.dataset.status = job.status;
      updateElapsed();
      const snapshots = result.snapshots ?? result.pages ?? 0;
      const totalSnapshots = result.total_snapshots ?? result.total_pages ?? 0;
      status.dataset.jobId = job.id;
      status.dataset.exitCode = job.exit_code ?? '';
      status.dataset.exportPath = result.destination || '';
      stop.hidden = !job.can_cancel || job.status === 'exited';
      partNumber = result.part || partNumber;
      // The first part may hold everything. Only number it once discovery and
      // writing confirm that another part is needed, or a continuation starts.
      const multipart = partNumber > 1 || (result.complete && result.remaining > 0);
      const partLabel = multipart ? ` · Part ${partNumber}` : '';
      text.textContent = stopping ? `Stopping ${labels[format]} export…` : `Exporting ${labels[format]}${partLabel}…`;
      if (job.status === 'queued' && !stopping) {
        text.textContent = `${labels[format]} export queued${partLabel}`;
        const ahead = job.queued_ahead || 0;
        detail.textContent = ahead ? `${ahead} export${ahead === 1 ? '' : 's'} ahead of you.` : 'Your export is next.';
        progress.value = 0;
      } else if (!result.total_recordings && !result.total_pages) {
        detail.textContent = 'This may take several minutes.';
        progress.removeAttribute('value');
      }
      // Discovery totals grow, so show determinate progress only after the
      // writer has finished discovering the selected snapshots' saved files.
      if (result.total_recordings > 0 && result.total_bytes > 0) {
        progress.value = Math.min(0.99, (result.bytes || 0) / result.total_bytes);
        detail.textContent = `${snapshots} / ${totalSnapshots} snapshots · ${Math.floor(progress.value * 100)}% copied`;
      } else if (result.total_pages > 0) {
        progress.value = Math.min(0.99, (result.pages || 0) / result.total_pages);
        detail.textContent = `${snapshots} / ${totalSnapshots} ${totalSnapshots === 1 ? 'snapshot' : 'snapshots'} copied`;
      }
      if (job.status === 'exited') {
        if (!result.complete || job.exit_code !== 0) throw new Error(result.error || (stopping ? 'Export stopped' : 'Export failed'));
        status.classList.replace('info', 'success');
        dismiss.hidden = false;
        text.textContent = `${labels[format]}${partLabel}`;
        progress.value = 1;
        detail.hidden = false;
        detail.textContent = `${snapshots} ${snapshots === 1 ? 'snapshot' : 'snapshots'}`;
        if (format === 'html_zip' || format === 'wacz') {
          ready.hidden = false;
          const download = document.createElement('a');
          download.href = job.download_url;
          const filename = document.createElement('span');
          filename.className = 'export-download-filename';
          // Keep the extension visible and give the domain room before the date:
          // CSS truncates the middle without changing the actual download name.
          const date = document.createElement('span');
          date.className = 'export-download-date';
          date.textContent = job.filename.match(/^\d{8}_/)?.[0] || '';
          const name = document.createElement('span');
          name.className = 'export-download-name';
          const extension = document.createElement('span');
          extension.className = 'export-download-extension';
          const extensionStart = job.filename.lastIndexOf('.');
          name.textContent = job.filename.slice(date.textContent.length, extensionStart);
          extension.textContent = job.filename.slice(extensionStart);
          filename.append(date, name, extension);
          const size = document.createElement('span');
          size.textContent = formatSize(result.bytes);
          download.append(filename, size);
          download.title = job.filename;
          download.setAttribute('aria-label', `Download ${job.filename} (${formatSize(result.bytes)})`);
          const icon = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
          icon.setAttribute('viewBox', '0 0 24 24');
          icon.setAttribute('aria-hidden', 'true');
          const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
          path.setAttribute('d', 'M12 3v13m-5-5 5 5 5-5M4 15v5a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-5');
          icon.append(path);
          download.append(icon);
          download.setAttribute('download', job.filename);
          download.dataset.exportDownload = '';
          downloads.hidden = false;
          downloads.append(download);
          download.click();
        } else {
          const path = document.createElement('code');
          path.textContent = result.destination;
          dismiss.before(path);
        }
        if (result.remaining > 0) {
          const remaining = document.createElement('p');
          remaining.className = 'export-notification-detail';
          remaining.textContent = `${result.remaining_snapshots ?? result.remaining} snapshots remaining`;
          status.append(remaining);
          const next = document.createElement('button');
          next.type = 'button';
          next.textContent = `Export next part (${formatSize(result.max_bytes)} max)`;
          const cancel = document.createElement('button');
          cancel.type = 'button';
          cancel.textContent = `Cancel remaining (~${result.remaining_parts} ${result.remaining_parts === 1 ? 'part' : 'parts'})`;
          const actions = document.createElement('div');
          actions.className = 'export-notification-actions';
          actions.append(next, cancel);
          status.append(actions);
          dismiss.hidden = true;
          clearInterval(clock);
          // No job is queued while waiting: an accidental collection-wide
          // selection can consume at most one part without another click.
          const proceed = await new Promise(resolve => {
            next.addEventListener('click', () => resolve(true), {once: true});
            cancel.addEventListener('click', () => resolve(false), {once: true});
          });
          actions.remove();
          if (!proceed) {
            remaining.textContent = 'Remaining parts cancelled.';
            dismiss.hidden = false;
            return job;
          }
          remaining.remove();
          ready.hidden = true;
          status.classList.replace('success', 'info');
          status.dataset.status = 'queued';
          partNumber = result.part + 1;
          text.textContent = `Preparing ${labels[format]} next part…`;
          progress.removeAttribute('value');
          startedAt = performance.now();
          updateElapsed();
          clock = setInterval(updateElapsed, 1000);
          job = await jsonResponse(await fetch(job.next_url, {method: 'POST', headers, credentials: 'same-origin'}));
          continue;
        }
        return job;
      }
      await new Promise(resolve => setTimeout(resolve, pollAfter));
      const response = await fetch(job.status_url, {headers, credentials: 'same-origin'});
      // Admission can reject a status read while the background job continues.
      // Keep its last state and cancellation control, honoring the server delay.
      if (response.status === 429) {
        pollAfter = Math.max(1, Number(response.headers.get('Retry-After')) || 1) * 1000;
        continue;
      }
      pollAfter = 1000;
      job = await jsonResponse(response);
    }
  } catch (error) {
    status.dataset.status = 'failed';
    status.classList.remove('info', 'success');
    status.classList.add('error');
    status.setAttribute('role', 'alert');
    dismiss.hidden = false;
    text.textContent = `${labels[format]} · ${error.message}`;
    stop.hidden = true;
    detail.hidden = true;
    progress.hidden = true;
    throw error;
  } finally {
    clearInterval(clock);
    updateElapsed();
  }
}

document.addEventListener('click', event => {
  const link = event.target.closest('a[data-export-format][href]');
  if (!link) return;
  if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
  link.closest('[popover]')?.hidePopover?.();
  if (!archiveFormats.has(link.dataset.exportFormat)) return;
  event.preventDefault();
  const controls = link.closest('.snapshot-export-links');
  startSnapshotExport(link.href, {format: link.dataset.exportFormat, anchor: link, csrf: controls?.dataset.exportCsrf, session: controls?.dataset.exportSession === '1', api: controls?.dataset.exportApi === '1'}).catch(() => {});
});
