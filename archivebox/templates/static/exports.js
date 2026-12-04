const archiveFormats = new Set(['html_zip', 'wacz', 'html', 'replay']);
const labels = {html_zip: 'ZIP', wacz: 'WACZ', html: 'HTML', replay: 'ReplayWeb.page'};
const style = document.createElement('link');
style.rel = 'stylesheet';
style.href = new URL('exports.css', import.meta.url).href;
document.head.append(style);

window.archiveboxExportURL = link => {
  const format = link.dataset.exportFormat === 'rss_public' ? 'rss' : link.dataset.exportFormat;
  const url = new URL(link.dataset.exportRoute.replace('{format}', format), location.href);
  url.search = link.dataset.exportQuery;
  const menu = link.closest('[data-entry-filter]');
  if (menu?.dataset.entryValue) url.searchParams.set(menu.dataset.entryFilter, menu.dataset.entryValue);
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
    notifications.className = 'messagelist';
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
  detail.className = 'export-notification-detail';
  detail.textContent = 'This may take several minutes.';
  const progress = document.createElement('progress');
  progress.max = 1;
  progress.setAttribute('aria-label', `${labels[format]} export progress`);
  const elapsed = document.createElement('span');
  elapsed.className = 'export-notification-detail';
  // Keep the clock out of the live region so screen readers do not announce
  // every second while a background export is preparing or copying files.
  elapsed.setAttribute('aria-live', 'off');
  status.append(detail, progress, elapsed);
  const startedAt = performance.now();
  const updateElapsed = () => {
    const seconds = Math.floor((performance.now() - startedAt) / 1000);
    elapsed.textContent = `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')} elapsed`;
  };
  updateElapsed();
  const clock = setInterval(updateElapsed, 1000);
  let job;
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
      const result = job.result || {};
      status.dataset.status = job.status;
      status.dataset.jobId = job.id;
      status.dataset.exitCode = job.exit_code ?? '';
      status.dataset.exportPath = result.destination || '';
      stop.hidden = !job.can_cancel || job.status === 'exited';
      text.textContent = stopping ? `Stopping ${labels[format]} export…` : `Exporting ${labels[format]}…`;
      if (job.status === 'queued' && !stopping) {
        text.textContent = `${labels[format]} export queued`;
        const ahead = job.queued_ahead || 0;
        detail.textContent = ahead ? `${ahead} export${ahead === 1 ? '' : 's'} ahead of you. This may take several minutes.` : 'Your export is next.';
        progress.value = 0;
      } else if (!result.total_recordings && !result.total_pages) {
        detail.textContent = 'This may take several minutes.';
        progress.removeAttribute('value');
      }
      // Site exports have no overall timeout and outlive individual HTTP
      // requests. Discovery totals grow, so show determinate progress only
      // after the writer has finished discovering the selected recordings.
      if (result.total_recordings > 0 && result.total_bytes > 0) {
        progress.value = Math.min(0.99, (result.bytes || 0) / result.total_bytes);
        detail.textContent = `${result.recordings || 0} / ${result.total_recordings} recordings · ${Math.floor(progress.value * 100)}% copied. This may take several minutes.`;
      } else if (result.total_pages > 0) {
        progress.value = Math.min(0.99, (result.pages || 0) / result.total_pages);
        detail.textContent = `${result.pages || 0} / ${result.total_pages} ${result.total_pages === 1 ? 'page' : 'pages'} copied. This may take several minutes.`;
      }
      if (job.status === 'exited') {
        if (!result.complete || job.exit_code !== 0) throw new Error(result.error || (stopping ? 'Export stopped' : 'Export failed'));
        status.classList.replace('info', 'success');
        dismiss.hidden = false;
        text.textContent = `${labels[format]} export complete`;
        progress.value = 1;
        detail.hidden = false;
        detail.textContent = result.total_recordings
          ? `${result.recordings} recordings included · ${result.skipped_recordings || 0} omitted${result.skipped_recordings ? ' at the 4 GB limit' : ''}`
          : `${result.pages || 0} ${result.pages === 1 ? 'page' : 'pages'} included`;
        if (format === 'html_zip' || format === 'wacz') {
          const download = document.createElement('a');
          download.href = job.download_url;
          download.textContent = 'Download again';
          download.setAttribute('download', '');
          download.dataset.exportDownload = '';
          dismiss.before(download);
          download.click();
        } else {
          const path = document.createElement('code');
          path.textContent = result.destination;
          dismiss.before(path);
        }
        return job;
      }
      await new Promise(resolve => setTimeout(resolve, 1000));
      job = await jsonResponse(await fetch(job.status_url, {headers, credentials: 'same-origin'}));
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
