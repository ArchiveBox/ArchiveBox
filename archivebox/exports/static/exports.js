const labels = {html_zip: 'ZIP', wacz: 'WACZ', html: 'HTML'};
const archiveFormats = new Set(Object.keys(labels));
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

const panel = document.createElement('details');
panel.id = 'export-notifications';
panel.innerHTML = `
  <summary>
    <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3v13m-5-5 5 5 5-5M4 15v5a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-5"/></svg>
    Recent exports <span></span>
    <svg viewBox="0 0 24 24" aria-hidden="true"><path d="m6 15 6-6 6 6"/></svg>
  </summary>
  <ul aria-label="Export notifications"></ul>`;
const notifications = panel.querySelector('ul');
const count = panel.querySelector('summary span');
const card = document.createElement('template');
// Keep all server-provided filenames, errors and paths out of HTML markup.
card.innerHTML = `
  <li class="snapshot-export-status info" role="status" aria-live="polite">
    <strong></strong>
    <time aria-live="off"></time>
    <button type="button" class="stop" hidden>Stop</button>
    <button type="button" class="dismiss" aria-label="Dismiss notification" hidden>×</button>
    <p></p>
    <progress max="1"></progress>
    <a hidden><span></span><b></b>
      <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3v13m-5-5 5 5 5-5M4 15v5a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-5"/></svg>
    </a>
    <div hidden><span></span><button type="button"></button></div>
  </li>`;
function updateCount() {
  const running = notifications.querySelectorAll('.info').length;
  const ready = notifications.querySelectorAll('.success').length;
  count.textContent = [running && `${running} active`, ready && `${ready} ready`].filter(Boolean).join(' · ');
  panel.hidden = !notifications.childElementCount;
}

const quantity = n => `${n.toLocaleString()} ${n === 1 ? 'snapshot' : 'snapshots'}`;
const timeOfDay = date => new Date(date).toLocaleTimeString([], {hour: 'numeric', minute: '2-digit'});

export async function startSnapshotExport(url, {format, anchor, data = new FormData(), csrf = '', session = false, api = false, saved, nextPart} = {}) {
  if (!archiveFormats.has(format)) throw new Error('Unknown archive format');
  anchor?.closest('[popover]')?.hidePopover?.();
  if (!panel.isConnected) document.body.append(panel);
  const status = card.content.firstElementChild.cloneNode(true);
  const text = status.querySelector('strong');
  const detail = status.querySelector('p');
  const elapsed = status.querySelector('time');
  const stop = status.querySelector('.stop');
  const dismiss = status.querySelector('.dismiss');
  const progress = status.querySelector('progress');
  const label = labels[format];
  status.dataset.format = format;
  progress.setAttribute('aria-label', `${label} export progress`);
  dismiss.onclick = () => {status.remove(); updateCount();};
  if (saved) notifications.append(status);
  else {
    notifications.prepend(status);
    notifications.scrollTop = 0;
  }
  if (!saved || saved.status !== 'exited') panel.open = true;
  updateCount();
  let job = saved;
  let stopping = false;
  const headers = {'Accept': 'application/json', ...(csrf ? {'X-CSRFToken': csrf} : {})};
  stop.onclick = async () => {
    stop.disabled = true;
    try {
      await jsonResponse(await fetch(job.cancel_url, {method: 'POST', headers}));
      stopping = true;
    } catch (error) {text.textContent = error.message; stop.disabled = false;}
  };
  text.textContent = `Preparing ${label} export…`;
  if (session) data.set('session', '1');
  try {
    // Continuations inherit the first request's selection. Send a body only
    // for a new export, so the next-part POST has no empty multipart form.
    while (!job) {
      const body = nextPart ? undefined : api ? JSON.stringify(Object.fromEntries(data)) : data;
      const result = await jsonResponse(await fetch(url, {method: 'POST', body, headers: api ? {...headers, 'Content-Type': 'application/json'} : headers}));
      if (result.redirect) {
        status.remove();
        location.assign(result.redirect);
        return;
      }
      if (!result.review) {
        job = result;
        break;
      }
      // The server can ask again if a new Persona joined this selection.
      status.remove();
      updateCount();
      const decision = await window.reviewCaptureShare(result);
      if (!decision) return;
      notifications.prepend(status);
      updateCount();
      for (const [key, value] of Object.entries(decision)) data.set(key, value);
    }
    status.dataset.jobId = job.id;
    let pollAfter = 1000;
    while (true) {
      const result = job.result || {};
      status.dataset.status = job.status;
      status.dataset.exitCode = job.exit_code ?? '';
      status.dataset.exportPath = result.destination || '';
      const part = result.part || nextPart || 1;
      const multipart = part > 1 || (result.complete && result.remaining > 0);
      const title = label + (multipart ? ` · Part ${part}` : '');
      const snapshots = result.snapshots ?? result.pages ?? 0;
      const total = result.total_snapshots ?? result.total_pages ?? 0;
      stop.hidden = !job.can_cancel || job.status === 'exited';
      if (job.status === 'exited') {
        if (!result.complete || job.exit_code !== 0) throw new Error(result.error || (stopping ? 'Export stopped' : 'Export failed'));
        status.classList.replace('info', 'success');
        progress.hidden = true;
        text.textContent = title;
        detail.textContent = quantity(snapshots);
        elapsed.textContent = timeOfDay(job.ended_at);
        elapsed.title = new Date(job.ended_at).toLocaleString();
        if (job.delete_at) detail.textContent += ` · Expires ${new Date(job.delete_at).toLocaleString()}`;
        if (format === 'html') {
          detail.textContent += ` · ${result.destination}`;
          dismiss.hidden = false;
        } else {
          const download = status.querySelector('a');
          download.href = job.download_url;
          download.download = download.title = job.filename;
          download.dataset.exportDownload = '';
          download.querySelector('span').textContent = job.filename;
          download.querySelector('b').textContent = formatSize(result.bytes);
          download.setAttribute('aria-label', `Download ${job.filename} (${formatSize(result.bytes)})`);
          download.hidden = false;
          // Reopening the Library must never download an archive a second time.
          if (!saved) download.click();
        }
        if (result.remaining > 0 && job.next_url) {
          const actions = status.querySelector('div');
          actions.hidden = false;
          actions.querySelector('span').textContent = `${quantity(result.remaining_snapshots ?? result.remaining)} left`;
          const next = actions.querySelector('button');
          next.textContent = `Export ${label} part ${part + 1}`;
          // Starting a continuation adds a row. Earlier parts stay usable.
          next.onclick = async () => {
            next.disabled = true;
            actions.hidden = true;
            try {
              await startSnapshotExport(job.next_url, {format, csrf, nextPart: part + 1});
            } catch {
              actions.hidden = false;
              next.disabled = false;
            }
          };
        }
        return job;
      }
      text.textContent = stopping ? `Stopping ${title}…` : `Exporting ${title}…`;
      if (job.started_at) {
        const seconds = Math.max(0, Math.floor((Date.now() - Date.parse(job.started_at)) / 1000));
        elapsed.textContent = `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2,'0')} elapsed`;
        elapsed.title = `Started at ${timeOfDay(job.started_at)} · Timeout: ${job.timeout / 3600} hours`;
      }
      if (job.status === 'queued' && !stopping) {
        text.textContent = `${title} queued`;
        const ahead = job.queued_ahead;
        detail.textContent = ahead ? `${ahead} export${ahead === 1 ? '' : 's'} ahead of you` : 'Your export is next';
        progress.value = 0;
      } else if (total && snapshots < total) {
        progress.value = snapshots / total;
        detail.textContent = `${snapshots.toLocaleString()} of ${quantity(total)}`;
      } else {
        progress.removeAttribute('value');
        detail.textContent = total ? `Packing ${quantity(total)}…` : 'Preparing files…';
      }
      await new Promise(resolve => setTimeout(resolve, pollAfter));
      const response = await fetch(job.status_url, {headers});
      // Admission can reject a status read while the background job continues.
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
    text.textContent = `${label} · ${error.message}`;
    stop.hidden = detail.hidden = progress.hidden = elapsed.hidden = true;
    throw error;
  } finally {
    updateCount();
  }
}

// The server scopes history to the signed-in account, across Library filters.
// Restore running jobs by polling their status URL, never by re-posting a query.
const controls = document.querySelector('[data-export-jobs]');
if (controls) {
  async function restoreExports() {
    const previous = new Map([...notifications.querySelectorAll('.success')].map(row => [row.dataset.jobId, row]));
    const {jobs} = await jsonResponse(await fetch(controls.dataset.exportJobs));
    for (const saved of jobs) {
      previous.delete(saved.id);
      const row = notifications.querySelector(`[data-job-id="${saved.id}"]`);
      if (row) {
        if (!saved.next_url) row.querySelector('div').hidden = true;
      } else {
        startSnapshotExport(null, {format: saved.format, saved, csrf: controls.dataset.exportCsrf}).catch(() => {});
      }
    }
    // Files can expire while the panel is closed. Only remove rows that
    // were already finished before this request started.
    previous.forEach(row => row.remove());
    updateCount();
  }
  const refresh = () => restoreExports().catch(error => console.warn('Recent exports', error));
  panel.querySelector('summary').onclick = () => {if (!panel.open) refresh();};
  refresh();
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

window.archiveboxRefreshExportLinks = (doc, searchParams, updateSearch) => {
  document.querySelectorAll('a[data-export-format]').forEach(link => {
    // A Share dialog keeps its own record even as search streams new rows.
    if (link.closest('.share-link')) return;
    const menu = link.closest('.folder-menu');
    const format = 'a[data-export-format="' + link.dataset.exportFormat + '"]';
    const nextLink = menu
      ? doc.getElementById(menu.id)?.querySelector(format)
      : doc.querySelector('.snapshot-export-links:not(.snapshot-export-menu) ' + format);
    if (nextLink) {
      link.dataset.exportRoute = nextLink.dataset.exportRoute;
      link.dataset.exportQuery = nextLink.dataset.exportQuery;
    } else if (searchParams || menu?.closest('.folder-row')) {
      // Independently paginated branches retain their scope during streamed search.
      const currentView = doc.getElementById('snapshot-export-menu-sidebar')?.querySelector(format);
      const next = searchParams || (currentView && new URLSearchParams(currentView.dataset.exportQuery));
      if (!next) return;
      link.dataset.exportQuery = updateSearch(new URLSearchParams(link.dataset.exportQuery), next).toString();
    }
    if (link.hasAttribute('href')) link.href = window.archiveboxExportURL(link);
  });
};
