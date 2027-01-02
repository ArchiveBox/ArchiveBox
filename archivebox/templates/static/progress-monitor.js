window.LiveProgress(ui => {
    const {
        monitor, jobTree, selectJob, detailsVisible, patchProgressItem, serverNowMs, escapeHtml, escapeAttr, localDate, relativeCreatedAt, formatDuration,
        renderStatusBadge, renderDurationBadge, renderStepList, jobDuration,
        cpuIcon, clockIcon, diskIcon, taskIcon, retryLabel, rateLimitLabel,
    } = ui;
    let badgeIcons;
    function crawlJob(crawl) {
        return crawl.domains ? ` Job: ${crawl.domains}` : ` #${crawl.id.slice(-8)}`;
    }

    function browserPlaceholder(data) {
        const hookText = (item) => `${item.plugin || ''} ${item.hook_name || ''} ${item.label || ''}`.toLowerCase();
        const isChromeTab = (item) => item.plugin === 'chrome' && hookText(item).includes('chrome tab');
        let waiting = null;
        for (const crawl of data.active_crawls) {
            const setup = crawl.setup_plugins || [];
            const ready = (item) => item.status === 'succeeded' && hookText(item).includes('chrome wait');
            if (!setup.some(ready) && setup.some(item => item.status === 'started' && hookText(item).includes('chrome launch'))) {
                return {crawl, title: 'Launching browser'};
            }
            const snapshots = crawl.active_snapshots || [];
            if (snapshots.some(snapshot => !snapshot.all_plugins?.some(ready)
                && snapshot.all_plugins?.some(item => item.status === 'started' && isChromeTab(item)))) {
                return {crawl, title: 'Opening browser tab'};
            }
            const snapshot = snapshots.find(row => row.status === 'started'
                && row.all_plugins?.some(item => item.status === 'succeeded' && isChromeTab(item)));
            if (snapshot) return {crawl, snapshot, title: 'Browser finished'};
            // A bounded history may omit the launch hook between captures.
            if (!crawl.started_snapshots) waiting ||= {crawl, title: 'Waiting for capture'};
        }
        return data.active_crawls.some(crawl => crawl.started_snapshots) ? null : waiting;
    }


    function renderExtractorList(scopeId, extractors) {
        return renderStepList(scopeId, extractors.map(extractor => {
            const status = extractor.status;
            // Result rows name the hook without its extension (…daemon.bg), process rows with it.
            const background = /\.bg(\.|$)/.test(extractor.hook_name || '');
            const baseTitle = (extractor.output_path
                ? `${extractor.plugin || 'output'}: ${extractor.output_path}`
                : `${extractor.plugin || 'hook'}${extractor.hook_name ? `: ${extractor.hook_name}` : ''}`)
                + (extractor.navigation_error ? `\nPage load failed · ${extractor.navigation_error}` : '')
                + (status === 'started' && extractor.pid ? `\npid ${extractor.pid}` : '');
            return {...extractor, name: extractor.plugin, order: extractor.hook_name, background, title: baseTitle};
        }));
    }

    function retryLinks(attempts) {
        // Keep the URL and controls on the same line, even with multiple attempts.
        return attempts.map(({id, reason}, index) => {
            const title = [index ? 'Original attempt' : 'Previous attempt', reason].filter(Boolean).join(' · ');
            const summary = reason === 'ERR_HTTP_RESPONSE_CODE_FAILURE' ? 'HTTP failure'
                : reason.startsWith('ERR_') ? reason.slice(4).toLowerCase().replaceAll('_', ' ')
                : reason.startsWith('HTTP ') ? reason.slice(5, 8)
                : reason.toLowerCase();
            const label = summary ? 'Last error: ' + summary : 'Previous attempt';
            const original = '<svg aria-hidden="true" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M3 4v6h6M3 10a9 9 0 1 1 1 7M12 7v5l3 2"/></svg>';
            return `<a class="snapshot-retry task-retry" href="/admin/core/snapshot/${escapeAttr(id)}/change/"
                title="${escapeAttr(title)}" aria-label="${escapeAttr(title)}">${index ? original : escapeHtml(label)}</a>`;
        }).join('');
    }

    function renderSnapshot(snapshot) {
        if (Array.isArray(snapshot)) {
            snapshot = {
                id: snapshot[0],
                url: snapshot[1],
                title: snapshot[2],
                status: snapshot[3] || 'queued',
                rate_limited_until: snapshot[4],
                favicon_url: snapshot[5],
            };
        }
        const statusIcon = '<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><circle cx="12" cy="12" r="9"/><ellipse cx="12" cy="12" rx="4" ry="9"/><path d="M3 12h18"/></svg>';
        const adminUrl = snapshot.admin_url || `/admin/core/snapshot/${snapshot.id || 'unknown'}/change/`;
        const canCancel = snapshot.status === 'queued' || snapshot.status === 'started';
        const cancelBtn = canCancel
            ? `<button class="cancel-item-btn" data-cancel-type="snapshot" data-action="cancel" data-action-url="/api/v1/core/snapshot/${snapshot.id}" data-snapshot-id="${snapshot.id}" data-task-id="${snapshot.id}" data-label="✕" aria-label="Cancel snapshot" title="Cancel snapshot">✕</button>`
            : '';
        // Queued snapshots with nothing to report yet render as one compact
        // line; the status badge and cancel button already convey the state.
        const isIdleQueued = snapshot.status === 'queued'
            && !((snapshot.total_plugins || 0) > 0)
            && !['crashed', 'stalled', 'cancelled'].includes(snapshot.worker_state);
        // A STARTED capture with no live hook and no lease is not running: it
        // starts over from scratch when its crawl runs again. Show it with the
        // queue, not as an active capture with stale hook badges.
        const isInterruptedWaiting = snapshot.status === 'started' && snapshot.worker_state === 'interrupted';
        const collapsible = monitor.dataset.progressScope !== 'snapshot' && (snapshot.status === 'started' || snapshot.all_plugins?.length > 0);
        const compact = isIdleQueued || isInterruptedWaiting || (collapsible && ui.expandedTask !== snapshot.id);
        const media = stableTaskMedia(snapshot, null, !compact);
        const faviconHtml = media.favicon_ready_src
            ? `<img class="snapshot-favicon task-favicon" data-stable-media="favicon" data-media-url="${escapeAttr(media.favicon_ready_url)}" src="${escapeAttr(media.favicon_ready_src)}" alt="" decoding="async" loading="lazy" onload="this.dataset.loaded='1'" onerror="failedProgressImage(this)">`
            : '';
        const icon = faviconHtml || `<span class="snapshot-favicon task-favicon">${statusIcon}</span>`;
        if (isIdleQueued || isInterruptedWaiting) {
            const queuedUrl = snapshot.full_url || snapshot.url || '(no URL)';
            const queuedTooltip = (snapshot.title && snapshot.title !== queuedUrl ? `${snapshot.title}\n${queuedUrl}` : queuedUrl)
                + (isInterruptedWaiting ? '\nInterrupted: will be captured again from scratch when its crawl runs' : '');
            const until = snapshot.rate_limited_until;
            const history = retryLinks(snapshot.retry_history || []);
            // Leave the hostname visible when a narrow row also carries an error.
            const prefix = history && queuedUrl.match(/^https?:\/\/(?:www\.)?/i)?.[0];
            const queuedLabel = prefix
                ? `<span class="url-prefix">${escapeHtml(prefix)}</span>${escapeHtml(queuedUrl.slice(prefix.length))}`
                : escapeHtml(queuedUrl);
            const queuedBadge = until > serverNowMs()
                ? `<span data-rate-limited-until="${Number(until)}">${rateLimitLabel(until)}</span>`
                : renderStatusBadge(isInterruptedWaiting ? 'interrupted' : 'queued');
            return `
            <div class="snapshot-item task-item queued-compact" data-snapshot-id="${escapeAttr(snapshot.id || '')}" data-task-id="${escapeAttr(snapshot.id || '')}">
                <div class="snapshot-header task-header parallel">
                    <a class="snapshot-header-link task-header-link" href="${adminUrl}" title="${escapeAttr(queuedTooltip)}">
                        <span class="snapshot-queued-icon task-queued-icon"></span>
                        ${icon}
                        <span class="snapshot-queued-label task-queued-label">${queuedLabel}</span>
                    </a>
                    ${history}
                    ${queuedBadge}
                    ${cancelBtn}
                </div>
            </div>
        `;
        }
        const snapshotPidHtml = snapshot.worker_pid ? `<span class="pid-label compact">pid ${snapshot.worker_pid}</span>` : '';
        const snapshotDurationHtml = renderDurationBadge(snapshot.started);
        const urlText = snapshot.full_url || snapshot.url || '';
        const titleText = snapshot.title || urlText;
        // Keep rows compact even as the last siblings finish. Only build the
        // hook grid and load preview images for a snapshot the viewer opened.
        if (compact) {
            const hooks = snapshot.all_plugins || [];
            const running = hooks.filter(h => h.status === 'started');
            const foreground = running.find(h => !h.hook_name?.includes('.bg'));
            const work = foreground || running.find(h => !h.hook_name?.includes('.daemon')) || running[0];
            const stage = snapshot.navigation_error || work?.label || work?.plugin ||
                (snapshot.worker_state === 'running' ? 'Running' : 'Waiting');
            const settled = hooks.filter(h => ['succeeded', 'failed', 'skipped', 'noresults'].includes(h.status)).length;
            const total = snapshot.total_plugins || 0;
            const detail = running.map(h => h.label || h.plugin).join(', ') || stage;
            const toggle = `<button type="button" class="snapshot-toggle task-toggle" aria-expanded="false" title="${escapeAttr(urlText + '\n' + detail)}">
                ${icon}
                <span class="snapshot-title task-title">${escapeHtml(urlText.replace(/^https?:\/\//, ''))}</span>
                ${snapshot.depth >= 1 ? `<span>Depth ${snapshot.depth}</span>` : ''}
                <span class="snapshot-stage task-stage ${snapshot.navigation_error ? 'error' : work ? 'running' : ''}">${escapeHtml(stage)}</span>
                <span class="hook-progress" title="Finished hooks">${settled}/${total || '…'}</span>
                <span class="progress-bar-container"><span class="progress-bar snapshot task" style="width:${snapshot.progress || 0}%"></span></span>
            </button>`;
            return `<div class="snapshot-item task-item" data-snapshot-id="${escapeAttr(snapshot.id)}" data-task-id="${escapeAttr(snapshot.id)}">
                <div class="snapshot-header task-header parallel">${toggle}${snapshotDurationHtml || '<span class="duration-badge"></span>'}${cancelBtn}</div>
            </div>`;
        }
        const previewSrc = media.preview_ready_src || media.favicon_ready_src;
        const previewMediaUrl = media.preview_ready_src ? media.preview_ready_url : media.favicon_ready_url;
        const previewHtml = previewSrc
            ? `<a class="snapshot-preview task-preview" data-stable-media="preview" data-media-url="${escapeAttr(previewMediaUrl)}" href="${escapeAttr(media.preview_link || snapshot.view_url || adminUrl)}" title="Open snapshot output"><img src="${escapeAttr(previewSrc)}" alt="" decoding="async" loading="lazy" onload="this.dataset.loaded='1'" onerror="failedProgressImage(this)"><span class="snapshot-preview-loading task-preview-loading">▤</span></a>`
            : `<a class="snapshot-preview task-preview placeholder" data-stable-media="placeholder" href="${escapeAttr(snapshot.view_url || adminUrl)}" title="Open snapshot">${statusIcon}</a>`;

        let extractorHtml = '';
        if (snapshot.all_plugins && snapshot.all_plugins.length > 0) {
            extractorHtml = renderExtractorList(String(snapshot.id), snapshot.all_plugins);
        }

        const hasProcessEntries = (snapshot.all_plugins || []).some(extractor => extractor.source === 'process');
        const hasArchiveResults = (snapshot.all_plugins || []).some(extractor => extractor.source === 'archiveresult');
        const processOnly = hasProcessEntries && !hasArchiveResults;
        const runningProcessCount = (snapshot.all_plugins || []).filter(extractor => extractor.source === 'process' && extractor.status === 'started').length;
        const failedProcessCount = (snapshot.all_plugins || []).filter(extractor => extractor.source === 'process' && extractor.status === 'failed').length;
        // A STARTED row with no live hook and no runner lease was interrupted;
        // it is captured again from scratch, so nothing is counting up.
        const isInterrupted = snapshot.worker_state === 'interrupted';
        const snapshotBadge = isInterrupted ? 'interrupted' : (snapshot.status || 'unknown');
        const snapshotMeta = isInterrupted
            ? '<span style="color:light-dark(#885108, #edd195)">Interrupted, waiting to be captured again from scratch</span>'
            : (snapshot.total_plugins || 0) > 0
            ? processOnly
                ? runningProcessCount > 0
                    ? `Running ${runningProcessCount}/${snapshot.total_plugins || 0} setup hooks`
                    : failedProcessCount > 0
                        ? `${failedProcessCount} setup hook${failedProcessCount === 1 ? '' : 's'} failed`
                        : `${snapshot.completed_plugins || 0}/${snapshot.total_plugins || 0} setup hooks`
                : hasProcessEntries
                    ? `${snapshot.completed_plugins || 0}/${snapshot.total_plugins || 0} tasks${(snapshot.failed_plugins || 0) > 0 ? ` <span style="color:light-dark(#b4232a, #ff9996)">(${snapshot.failed_plugins} failed)</span>` : ''}${runningProcessCount > 0 ? ` <span style="color:light-dark(#885108, #edd195)">(${runningProcessCount} hooks running)</span>` : ''}`
                    : `${snapshot.completed_plugins || 0}/${snapshot.total_plugins || 0} extractors${(snapshot.failed_plugins || 0) > 0 ? ` <span style="color:light-dark(#b4232a, #ff9996)">(${snapshot.failed_plugins} failed)</span>` : ''}`
            : snapshot.worker_state === 'crashed'
                ? '<span style="color:light-dark(#b4232a, #ff9996)">Worker stopped before extractors started</span>'
                : snapshot.worker_state === 'stalled'
                    ? '<span style="color:light-dark(#885108, #edd195)">Waiting for runner to resume</span>'
                    : snapshot.worker_state === 'cancelled'
                        ? '<span style="color:light-dark(#526171, var(--muted))">Cancelled before completion</span>'
                        : 'Waiting for extractors...';

        return `
            <div class="snapshot-item task-item" data-snapshot-id="${escapeAttr(snapshot.id || '')}" data-task-id="${escapeAttr(snapshot.id || '')}" data-status="${escapeAttr(snapshotBadge)}">
                <div class="snapshot-header task-header">
                    ${collapsible ? `<button type="button" class="snapshot-toggle task-toggle" aria-expanded="true" aria-label="Collapse hooks"></button>` : ''}
                    ${previewHtml}
                    <a class="snapshot-header-link task-header-link" href="${adminUrl}">
                        <div class="snapshot-info task-info">
                            <div class="snapshot-title-line task-title-line">
                                ${faviconHtml}
                                <span class="snapshot-title task-title ${titleText === urlText ? 'snapshot-url task-url' : ''}" title="${escapeAttr(titleText)}">${escapeHtml(titleText)}</span>
                                ${snapshotPidHtml}
                                ${snapshotDurationHtml}
                            </div>
                            ${titleText !== urlText ? `<div class="snapshot-url task-url">${escapeHtml(urlText)}</div>` : ''}
                            <div class="snapshot-meta task-meta${snapshot.total_plugins > 0 ? ' extractor-count step-count' : ''}">
                                ${snapshot.navigation_error && !isInterrupted ? `<strong>Page load failed · ${escapeHtml(snapshot.navigation_error)}</strong> · ` : ''}${snapshotMeta}
                            </div>
                        </div>
                        ${renderStatusBadge(snapshotBadge)}
                    </a>
                    ${cancelBtn}
                </div>
                <div class="snapshot-progress task-progress">
                    <div class="progress-bar-container">
                        <div class="progress-bar snapshot task ${((processOnly && runningProcessCount > 0) || (snapshot.status === 'started' && !isInterrupted && (snapshot.progress || 0) === 0)) ? 'indeterminate' : ''}"
                             style="width: ${snapshot.progress || 0}%"></div>
                    </div>
                </div>
                ${extractorHtml}
            </div>
        `;
    }

    function crawlAction(crawl) {
        const paused = crawl.status === 'paused' || crawl.is_paused;
        const action = paused ? 'resume' : crawl.status === 'started' ? 'pause' : 'start';
        const icon = action === 'pause' ? 'Ⅱ' : '▶';
        const title = paused ? 'Resume crawl' : action === 'pause' ? 'Pause crawl'
            : crawl.has_started ? 'Resume crawl now' : 'Start crawl now';
        return `<button type="button" class="crawl-action-btn job-action-btn pause-item-btn" data-crawl-action="${action}" data-action="${action}" data-action-url="/api/v1/crawls/crawl/${crawl.id}" data-crawl-id="${crawl.id}" data-job-id="${crawl.id}"
            data-label="${icon}" title="${title}" aria-label="${escapeAttr(title + crawlJob(crawl))}">${icon}</button>`;
    }

    function renderCrawl(crawl, crawlTabs) {
        const expanded = ui.expandedJob === 'auto' ? !crawl.collapsed : ui.expandedJob === crawl.id;
        const adminUrl = `/admin/crawls/crawl/${crawl.id || 'unknown'}/change/`;
        const adminFieldUrl = (fieldName) => `${adminUrl}#id_${fieldName}`;
        const crawlBadge = (icon, value, href, title, style = '', label = '') => {
            const tag = href ? 'a' : 'span';
            const hrefAttr = href ? ` href="${escapeAttr(href)}"` : '';
            const symbol = icon ? `<svg viewBox="0 0 24 24" aria-hidden="true">${icon}</svg>` : '';
            return `<${tag} class="crawl-badge job-badge ${style}"${hrefAttr} title="${escapeAttr(title)}" aria-label="${escapeAttr(title + ': ' + value)}">
                ${symbol}${label ? `<b>${escapeHtml(label)}</b> ` : ''}<span>${escapeHtml(value)}</span></${tag}>`;
        };
        const crawlId = (crawl.id || 'unknown').toString();
        const crawlShortId = crawlId === 'unknown' ? 'unknown' : crawlId.slice(-8);
        // Crawl headers use the submission date, including time spent queued.
        // Snapshot and hook timers below measure actual execution durations.
        const createdMs = Date.parse(crawl.started);
        const createdDate = Number.isFinite(createdMs) ? localDate.format(createdMs) : '';
        const createdHtml = createdDate
            ? `<time class="duration-badge" datetime="${escapeAttr(crawl.started)}" data-created-ms="${createdMs}" title="${escapeAttr(createdDate)}">${escapeHtml(relativeCreatedAt(createdMs))}</time>`
            : '';
        const canCancel = crawl.status === 'queued' || crawl.status === 'started' || crawl.status === 'paused';
        const cancelBtn = canCancel
            ? `<button class="cancel-item-btn" data-cancel-type="crawl" data-action="cancel" data-action-url="/api/v1/crawls/crawl/${crawl.id}" data-crawl-id="${crawl.id}" data-job-id="${crawl.id}" data-label="✕" aria-label="Cancel crawl" title="Cancel crawl">✕</button>`
            : '';
        const actions = canCancel ? crawlAction(crawl) + cancelBtn : '';
        const queued = crawl.status === 'queued';
        const limited = crawl.rate_limited_until > serverNowMs();
        const until = Number(limited ? crawl.rate_limited_until : crawl.retry_at);
        const status = queued && until > serverNowMs()
            ? `<span class="status-badge queued" data-${limited ? 'rate-limited-until' : 'retry-at'}="${until}" title="${escapeAttr(localDate.format(until))}">${limited ? rateLimitLabel(until) : retryLabel(until)}</span>`
            : queued && 'has_started' in crawl
                ? `<span class="status-badge queued">Queued · ${crawl.has_started ? 'Resume' : 'New'}</span>`
                : renderStatusBadge(crawl.is_paused ? 'paused' : crawl.status);
        const job = crawlJob(crawl);
        const source = crawl.source ? ` (from ${crawl.source})` : '';
        const name = escapeAttr('Crawl' + job + source);
        const toggle = `<button type="button" class="crawl-toggle job-toggle" aria-expanded="${expanded}" aria-label="${expanded ? 'Collapse' : 'Expand'} ${name}"></button>`;


        let snapshotsHtml = '';
        if (expanded && crawl.active_snapshots && crawl.active_snapshots.length > 0) {
            snapshotsHtml = crawl.active_snapshots.map(renderSnapshot).join('');
        }
        const queuedSnapshotsNote = renderOverflowNotes(crawl.hidden_snapshots, 'snapshot', crawlId);
        let setupHtml = '';
        // Keep the full setup history for the browser launch indicator.
        const failures = expanded && crawl.setup_plugins?.filter(hook => hook.status === 'failed');
        if (failures?.length) {
            setupHtml = `
                <div class="snapshot-item task-item crawl-setup job-setup">
                    <span>
                        <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M14 6l4 4 4-4a6 6 0 0 1-8 7l-8 8a2 2 0 0 1-3-3l8-8a6 6 0 0 1 7-8z"/></svg>
                        Crawl Setup
                    </span>
                    ${renderExtractorList(`setup-${crawl.id}`, failures)}
                </div>
            `;
        }

        // Before the runner creates snapshot rows, show the seed in the
        // same space as a queued URL. The header already shows its status.
        let warningHtml = '';
        if (crawl.status === 'queued' && !crawl.can_start) {
            warningHtml = `<div class="runner-message"><a href="${escapeAttr(adminUrl)}">Add URLs to start this crawl</a></div>`;
        } else if (crawl.status === 'queued' && !crawl.is_paused) {
            const seed = !crawl.total_snapshots && crawl.urls_preview;
            if (seed) {
                warningHtml = `<div class="crawl-queued job-queued">
                    <span class="snapshot-queued-icon task-queued-icon"></span><a class="snapshot-queued-label task-queued-label" href="${escapeAttr(adminUrl)}">${escapeHtml(seed)}</a>
                </div>`;
            }
        } else if (crawl.needs_runner && monitor.dataset.progressScope !== 'snapshot') {
            warningHtml = `
                <div class="runner-message">
                    Waiting for a runner. Start <code>archivebox run</code> in the collection directory to resume.
                    <a href="/admin/environment/logs/">View logs</a>
                </div>
            `;
        } else if (crawl.worker_state === 'cancelled') {
            warningHtml = `
                <div style="padding: 8px 14px; background: rgba(139, 148, 158, 0.1); border-top: 1px solid light-dark(#6e7681, var(--muted)); color: light-dark(#526171, var(--muted)); font-size: 11px;">
                    Crawl was cancelled. ${crawl.cancelled_snapshots || 0} snapshot${(crawl.cancelled_snapshots || 0) === 1 ? '' : 's'} stopped before completion.
                </div>
            `;
        }

        // Show crawl-scale limits and sealed output sizes from DB metadata.
        const currentUrlCount = Math.max(crawl.total_snapshots || 0, crawl.urls_count || 0);
        const done = crawl.completed_snapshots || 0;
        const elapsed = crawl.first_snapshot_at
            ? Math.max(0, (serverNowMs() - Date.parse(crawl.first_snapshot_at)) / 1000)
            : crawl.total_snapshots ? null : 0;
        // The crawl timeout runs on wall time, even when captures overlap or
        // the queue stalls. Time and AVG only measure recorded capture work.
        const pace = done && elapsed != null ? elapsed / done : null;
        const avgTime = done ? crawl.avg_snapshot_time : null;
        const timeout = crawl.crawl_timeout;
        // The byte sample can lag the completed count. Project the sampled
        // average over all URLs so a newly finished row isn't lost between polls.
        const predict = done >= 2 && done < currentUrlCount;
        const limitBadge = (icon, field, title, used, max, maxText, average = 0) => {
            let style = '';
            if (max > 0 && used != null) {
                if (field && field === crawl.limit_stop_reason) style = 'blocked';
                else if (used >= max) style = 'error';
                else if (used >= max * 0.8) style = 'warning';
                else if (predict && average * currentUrlCount > max) style = 'warning projected';
            }
            if (!style) return '';
            return crawlBadge(icon, maxText, adminFieldUrl(field), title, style, 'MAX');
        };
        const hasSettings = expanded && !crawl.collapsed;
        // Keep live measurements together so limits appearing mid-crawl never
        // move them or hide them behind the settings button on phones.
        const showDisk = crawl.disk_bytes || (crawl.status === 'started' && monitor.dataset.progressScope !== 'snapshot' && !monitor.classList.contains('is-guest'));
        const resources = hasSettings ? [
            crawl.ram_bytes != null ? crawlBadge('', crawl.ram_display, '', 'Resident memory of active hooks and their child processes', '', 'RAM') : '',
            crawl.cpu_percent != null ? crawlBadge(cpuIcon, `${Math.round(crawl.cpu_percent)}%`, '', 'Share of available CPU used by this crawl') : '',
            showDisk ? crawlBadge(diskIcon, crawl.disk_display || '…', '', 'Total saved output of all URLs in this crawl') : '',
            crawl.active_time != null ? crawlBadge(clockIcon, jobDuration(crawl.active_time), '', 'Time with at least one capture running') : '',
        ].join('') : '';
        const urls = crawlBadge('', currentUrlCount, adminFieldUrl('max_urls'), 'URLs in crawl · Edit max URLs', '', 'URLs');
        const urlLimit = limitBadge('', 'max_urls', 'Edit max URLs', currentUrlCount, crawl.max_urls, crawl.max_urls);
        const timeLimit = limitBadge(clockIcon, 'crawl_timeout', `Edit max crawl time · ${jobDuration(elapsed)} elapsed including waits`,
            elapsed, timeout, jobDuration(timeout, true), pace);
        const averageTime = avgTime != null ? crawlBadge(clockIcon, `${avgTime < 3600 ? Math.round(avgTime) + 's' : jobDuration(avgTime)}/URL`,
            '', 'Average active capture time per completed snapshot', '', 'AVG') : '';
        const diskLimit = limitBadge(diskIcon, 'crawl_max_size', `Edit max crawl size · ${crawl.disk_display || crawl.crawl_output_size_display} used`,
            crawl.disk_bytes ?? crawl.crawl_output_size, crawl.max_crawl_size, crawl.max_crawl_size_display, crawl.avg_snapshot_size);
        const averageSize = done && crawl.avg_snapshot_size != null ? crawlBadge(taskIcon, `${crawl.avg_snapshot_size_display}/URL`,
            '', 'Average disk usage per completed snapshot', '', 'AVG') : '';
        const snapshotLimit = limitBadge(taskIcon, 'snapshot_max_size', `Edit max snapshot size · ${crawl.avg_snapshot_size_display} average · ${crawl.max_snapshot_size_display} limit per URL`,
            crawl.avg_snapshot_size, crawl.max_snapshot_size, `${crawl.max_snapshot_size_display}/URL`);
        const usage = (label, total, average) => {
            const pairs = [total, average].filter(Boolean).map(pair => `<span>${pair}</span>`).join('');
            return pairs ? `<span class="crawl-usage job-usage" role="group" aria-label="${label}">${pairs}</span>` : '';
        };
        const crawlBadges = hasSettings ? [
            resources ? `<span class="crawl-resources job-resources" role="group" aria-label="Crawl resource usage">${resources}</span>` : '',
            // Public snapshot viewers get no persona: it names a private login.
            crawl.persona ? crawlBadge('<circle cx="12" cy="7" r="4"/><path d="M4 21v-2a6 6 0 0 1 6-6h4a6 6 0 0 1 6 6v2"/>', crawl.persona, crawl.persona_admin_url, 'Edit persona config') : '',
            usage('URLs', urls + urlLimit),
            crawl.max_depth >= 1 ? crawlBadge('<circle cx="4" cy="18" r="2.5"/><circle cx="20" cy="18" r="2.5"/><path d="M4 12a8 8 0 0 1 16 0m-4-3 4 3 3-4"/>', `Depth ${crawl.max_depth}`, adminFieldUrl('max_depth'), 'Edit crawl depth') : '',
            crawl.tags?.length ? crawlBadge('<path d="M3 3h9l10 10-9 9L3 12z"/><circle cx="8" cy="8" r="1.4"/>', crawl.tags.join(', '), adminFieldUrl('tags_editor'), 'Edit crawl tags') : '',
            usage('Crawl time', timeLimit, averageTime),
            usage('Disk usage', diskLimit, averageSize + snapshotLimit),
        ].join('') : '';
        const host = (crawl.hostname || '').replace(/\.local\.?$/i, '');
        // Queued previews omit snapshot counts. Show those on expansion
        // so a missing count never appears as 0/0 in the queue.
        const statsHtml = queued && !expanded ? '' : [
            host ? crawlBadge('<rect x="3" y="3" width="18" height="7" rx="2"/><rect x="3" y="14" width="18" height="7" rx="2"/><path d="M6 6.5h2M6 17.5h2"/>', host, '', 'Machine', 'machine') : '',
            crawlBadge('<circle cx="12" cy="12" r="9"/><path d="m8 12 3 3 5-6"/>', `${done}/${currentUrlCount}`, '', 'Finished snapshots', 'done'),
            crawl.failed_snapshots ? crawlBadge('<path d="M10 4 2 19q-1 2 2 2h16q3 0 2-2L14 4q-2-4-4 0Z M12 9v5m0 3v.3"/>',
                String(crawl.failed_snapshots), '', 'Pages the browser failed to load', 'failed') : '',
        ].join('');
        const showTabs = !expanded && crawlTabs?.length;
        const details = escapeAttr(`Crawl #${crawlShortId} · ${createdDate} · ${crawl.created_by || 'unknown'}`);
        // Reuse the browser's rendered icon and title, without a second
        // preview loader or a close control that could hide a running tab.
        const strip = showTabs ? `<div class="tabs crawl-tabs job-tabs" role="tablist" aria-label="${name} tabs">
            ${crawlTabs.map(button => `<div class="preview-tab" role="presentation" data-target-id="${button.dataset.targetId}">
                <button type="button" role="tab" class="tab" aria-selected="${button.getAttribute('aria-selected')}"
                    title="${escapeAttr(button.title)}" aria-controls="${viewport.id}">${button.innerHTML}</button>
            </div>`).join('')}
        </div>` : '';

        return `
            <div class="crawl-item job-item ${expanded ? 'expanded' : 'compact'} ${escapeAttr(crawl.status)}" data-crawl-id="${crawl.id || 'unknown'}" data-job-id="${crawl.id || 'unknown'}">
                <div class="crawl-header job-header">
                    ${toggle}
                    <div class="crawl-header-link job-header-link">
                        <div class="crawl-info job-info">
                            <a class="crawl-label job-label crawl-title-link job-title-link" href="${escapeAttr(adminUrl)}" title="${name}&#10;${details}" aria-label="${name}"><strong>Crawl<span>${escapeHtml(job)}</span></strong><span>${escapeHtml(source)}</span></a>
                            ${strip}
                            <div class="crawl-stats job-stats">
                                ${status}
                                ${statsHtml}
                                ${createdHtml}
                            </div>
                            <div class="crawl-actions job-actions">
                                ${hasSettings ? `<button type="button" class="crawl-settings job-settings" aria-label="Crawl settings" title="Crawl settings" aria-expanded="${ui.settingsJob === crawlId}">
                                    <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 7h3m6 0h9M3 17h9m6 0h3"/><circle cx="9" cy="7" r="3"/><circle cx="15" cy="17" r="3"/></svg>
                                </button>` : ''}
                                ${actions}
                            </div>
                        </div>
                        ${hasSettings ? `<div class="crawl-badges job-badges">${crawlBadges}</div>` : ''}
                    </div>
                </div>
                <div class="crawl-progress job-progress">
                    <div class="progress-bar-container">
                        <div class="progress-bar crawl job ${crawl.status === 'started' && (crawl.progress || 0) === 0 ? 'indeterminate' : ''}"
                             style="width: ${crawl.progress || 0}%"></div>
                    </div>
                </div>
                ${!expanded ? '' : crawl.collapsed ? '<div class="idle-message">Loading crawl progress…</div>' : `
                ${warningHtml}
                ${setupHtml || snapshotsHtml || queuedSnapshotsNote ? `<div class="crawl-body job-body">
                    <div class="snapshot-list task-list">
                        ${setupHtml}
                        ${snapshotsHtml}
                        ${queuedSnapshotsNote}
                    </div>
                </div>` : ''}`}
            </div>
        `;
    }

    // Each truncated section links to the admin list holding the rest.
    function renderOverflowNotes(hidden, noun, crawlId = '') {
        return (hidden || []).map(item => {
            const count = Number(item.count || 0);
            const bucket = crawlId ? `${crawlId.replaceAll('-', '')}:${item.status}` : '';
            const expand = bucket && bucket !== ui.expandedTaskBucket
                ? ` data-expand-progress-tasks="${escapeAttr(bucket)}" data-expand-progress-snapshots="${escapeAttr(bucket)}"` : '';
            const verb = expand || noun !== 'snapshot' ? 'Show' : 'View';
            const suffix = !expand && noun === 'snapshot' ? ' in Snapshots' : '';
            return `<div class="progress-overflow-note"><a href="${escapeAttr(item.url)}"${expand}>${verb} ${count.toLocaleString()} more ${escapeHtml(item.status)} ${noun}${count === 1 ? '' : 's'}${suffix}</a></div>`;
        }).join('');
    }

    const jobs = document.getElementById('filesystem-background-jobs');
    const jobTemplate = document.getElementById('filesystem-background-job');
    // Worker rows outlive an idle monitor. Forward taps to its visible
    // button so an idle tap can't change the saved preference for later.
    jobs?.addEventListener('click', () => {
        const toggle = monitor.querySelector('#progress-collapse');
        if (toggle.getClientRects().length) toggle.click();
    });

    let jobExpiry;
    function updateFilesystemBackgroundJobs(samples) {
        if (!jobs || !jobTemplate || !samples) return;
        clearTimeout(jobExpiry);
        const now = serverNowMs() / 1000;
        const active = samples.filter(s => s.done < s.total && now < s.at + 120);
        jobs.hidden = !active.length;
        const notice = jobs.closest('#archivebox-migrations');
        if (notice) notice.hidden = jobs.hidden;
        // Keep the same elements across polls so the activity indicators
        // don't restart and an empty queue removes only its own row.
        while (jobs.childElementCount > active.length) jobs.lastElementChild.remove();
        active.forEach(({label, done, total, unit, queued, detail, start, rate, indeterminate}, index) => {
            if (!jobs.children[index]) jobs.append(jobTemplate.content.cloneNode(true));
            const row = jobs.children[index];
            const heading = row.querySelector('b');
            heading.textContent = label;
            heading.classList.toggle('running', !queued);
            row.querySelector('[data-status]').textContent = queued ? 'Queued' : '';
            const bar = row.querySelector('progress');
            bar.setAttribute('aria-label', label);
            // Workers can discover more work as they go. The counts so far
            // are real, but only a known final total supports a percent or ETA.
            const waiting = queued && !done;
            const measured = !waiting && !indeterminate;
            if (!measured) bar.removeAttribute('value');
            else bar.value = done / total;
            row.querySelector('strong').textContent = measured ? Math.floor(100 * done / total) + '%' : '';
            const count = (waiting ? '' : done.toLocaleString() + '/') + total.toLocaleString();
            const stats = [count + ' ' + (total === 1 ? unit.replace(/s$/, '') : unit)];
            const elapsed = start ? Math.max(0, now - start) : 0;
            if (elapsed >= 1) stats.push(formatDuration(elapsed));
            if (!rate && done && elapsed > 0) rate = done / elapsed;
            if (measured && !queued && rate > 0) stats.push('ETA ~' + formatDuration(Math.max(1, (total - done) / rate)));
            row.querySelector('.abx-count').textContent = stats.join(' · ');
            row.querySelector('.abx-name').textContent = detail || '';
        });
        if (active.length) {
            const expires = Math.min(...active.map(s => s.at + 120));
            jobExpiry = setTimeout(() => updateFilesystemBackgroundJobs(active), (expires - now) * 1000 + 1);
        }
    }

    const screencastPanel = document.getElementById('screencast-panel');
    const taskMedia = new Map();
    function stableTaskMedia(task, tabButton, preview = !tabButton) {
        // The progress endpoint can briefly omit media URLs while output
        // rows settle. Keep displaying the last *loaded* image while probing
        // new URLs offscreen: an output URL may 404 until its capture finishes.
        const taskId = String(task.id || '');
        const media = taskMedia.get(taskId) || {};
        if (task.favicon_url && task.favicon_url !== media.favicon_url) {
            media.favicon_url = task.favicon_url;
            media.favicon_next_probe = 0;
            media.favicon_retry_delay = 5000;
        }
        if (preview && task.preview_url) {
            if (task.preview_url !== media.preview_url) {
                media.preview_url = task.preview_url;
                media.preview_next_probe = 0;
                media.preview_retry_delay = 5000;
            }
            media.preview_link = task.preview_link || media.preview_link;
        }
        if (taskId) taskMedia.set(taskId, media);
        probeTaskImage(media, 'favicon', tabButton);
        // Tabs and compact rows only need icons. Leave screenshot loading to the open view.
        if (preview) probeTaskImage(media, 'preview');
        return media;
    }
    function probeTaskImage(media, kind, tabButton) {
        const url = media[`${kind}_url`];
        if (!url || media[`${kind}_ready_url`] === url || media[`${kind}_probing`] === url || Date.now() < (media[`${kind}_next_probe`] || 0)) return;
        media[`${kind}_probing`] = url;
        const probe = new Image();
        probe.onload = function() {
            if (media[`${kind}_url`] !== url) return;
            media[`${kind}_ready_url`] = url;
            media[`${kind}_ready_src`] = probe.src;
            media[`${kind}_probing`] = '';
            media[`${kind}_retry_delay`] = 5000;
            if (tabButton?.isConnected) {
                probe.alt = '';
                tabButton.firstChild.replaceWith(probe);
                const mirror = jobTree.querySelector(`.job-tabs [data-target-id="${tabButton.dataset.targetId}"] .tab`);
                if (mirror) mirror.firstChild.replaceWith(probe.cloneNode());
            }
        };
        probe.onerror = function() {
            if (media[`${kind}_url`] !== url) return;
            media[`${kind}_probing`] = '';
            // A host with no earlier capture has nothing to retry. The
            // task's own URL resets the probe as soon as it arrives.
            if (kind === 'favicon' && options.staticIcon?.(probeUrl)) {
                media.favicon_next_probe = Infinity;
                return;
            }
            const delay = media[`${kind}_retry_delay`] || 5000;
            media[`${kind}_next_probe`] = Date.now() + delay;
            media[`${kind}_retry_delay`] = Math.min(delay * 2, 30000);
        };
        // A previous 404 may be cached. Bust only the background probe URL;
        // the visible card keeps its loaded image or fixed-size placeholder.
        const probeUrl = new URL(url, window.location.href);
        if (!options.staticIcon?.(probeUrl)) probeUrl.searchParams.set('progress_retry', String(Date.now()));
        probe.src = probeUrl.href;
    }
    window.failedProgressImage = function(img) {
        const taskId = img.closest('.task-item')?.dataset.taskId;
        const media = taskMedia.get(taskId);
        if (media) {
            for (const kind of ['favicon', 'preview']) {
                if (media[`${kind}_ready_src`] === img.src) {
                    media[`${kind}_ready_url`] = '';
                    media[`${kind}_ready_src`] = '';
                    media[`${kind}_next_probe`] = 0;
                }
            }
        }
        const preview = img.closest('.task-preview');
        if (preview) {
            preview.classList.add('placeholder');
            preview.innerHTML = '<span>▤</span>';
        } else img.remove();
    };
    function formatUrl(url) {
        if (!url) return '(no URL)';
        try {
            const u = new URL(url);
            return u.hostname.replace(/^www\./i, '') + (u.pathname === '/' ? '' : u.pathname);
        } catch {
            return String(url).substring(0, 50) + (String(url).length > 50 ? '...' : '');
        }
    }

    const tabs = screencastPanel.querySelector('.tabs');
    const picker = screencastPanel.querySelector('.open-preview select');
    const refreshFrame = screencastPanel.querySelector('.refresh-frame');
    const pauseTask = screencastPanel.querySelector('.pause-task');
    const pausingTasks = new Set();
    let openTabs = [];
    const omnibox = screencastPanel.querySelector('.omnibox');
    const viewport = screencastPanel.querySelector('.viewport');
    const placeholder = viewport.querySelector('.screencast-placeholder');
    const placeholderTitle = placeholder.querySelector('.screencast-placeholder-title');
    let selectedTab;
    let pinnedTab;
    let frameKey = '';
    let pendingFrame;
    let followUntil = 0;
    let lastTriedTab;
    const followedLoads = new Map();
    const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)');

    function canFollowTabs() {
        return !pinnedTab && (!ui.expandedJob || ui.expandedJob === 'auto') && !reducedMotion.matches
            && !screencastPanel.matches(':hover, :focus-within');
    }

    function showPlaceholder(title, finished = false) {
        viewport.querySelector('img')?.remove();
        placeholder.hidden = false;
        placeholder.classList.toggle('finished', Boolean(finished));
        placeholderTitle.textContent = title;
    }

    // An attached browser target can send valid JPEGs of its initial background
    // (light or dark) for the whole network wait. Conversely a page can paint
    // long before its load event. Check the first decoded surface only.
    function hasPaint(image) {
        const canvas = document.createElement('canvas');
        canvas.width = canvas.height = 64;
        const ctx = canvas.getContext('2d');
        ctx.drawImage(image, 0, 0, 64, 64);
        const pixels = ctx.getImageData(0, 0, 64, 64).data;
        // Canvas readback can vary by a few low bits even on a solid surface.
        return pixels.some((value, i) => Math.abs(value - pixels[i % 4]) > 4);
    }

    async function loadScreencastFrame(tab = selectedTab, refresh = false) {
        if (!selectedTab || pendingFrame || !detailsVisible() || !frameOnScreen || !monitor.isConnected) return;
        // An open tab may spend its first seconds on about:blank. A busy
        // worker still needs fresh frames until a screenshot replaces it.
        const current = viewport.querySelector('img');
        if (!refresh && tab.preview_url && current?.dataset.previewUrl === tab.preview_url) return;
        const needsPaint = !placeholder.hidden || Boolean(current?.dataset.cover);
        const first = needsPaint && !refresh && !pinnedTab;
        const candidates = [tab];
        if (first) {
            candidates.push(...openTabs.filter(other => other.id !== tab.id &&
                (!ui.expandedJob || ui.expandedJob === 'auto' || other.job_id === tab.job_id)));
            // Give navigating tabs a chance before probing page covers.
            candidates.sort((a, b) => Number(Boolean(a.cover_url)) - Number(Boolean(b.cover_url)));
        }
        // Decode one at a time and stop on first paint. A tab click or a new
        // capture invalidates the outstanding request, even after A → B → A.
        for (const candidate of candidates) {
            // The first frames are often identical blank JPEGs for every
            // tab. Try the worker's early cover once per attempt, then keep
            // sampling the selected tab until the actual page paints.
            const media = taskMedia.get(candidate.id);
            const cover = !refresh && !placeholder.hidden && candidate.cover_url && media?.cover !== candidate.cover_url;
            if (cover && media) media.cover = candidate.cover_url;
            if (!cover && candidate.cover_url && candidate.id !== selectedTab.id) continue;
            const source = cover ? candidate.cover_url : candidate.preview_url || candidate.screencast_url;
            if (!source) continue;
            const url = new URL(source, location.href);
            if (!cover && (!candidate.preview_url || refresh)) url.searchParams.set('v', Date.now());
            const image = new Image();
            pendingFrame = image;
            if (candidate.preview_url) image.dataset.previewUrl = candidate.preview_url;
            image.fetchPriority = 'high';
            if (cover) image.dataset.cover = 'true';
            image.alt = cover ? 'Page cover' : candidate.preview_url ? 'Saved screenshot' : 'Live view of the selected server tab';
            image.src = url.href;
            const decoded = await image.decode().then(() => true, () => false);
            if (pendingFrame !== image) return;
            pendingFrame = null;
            if (!detailsVisible() || !frameOnScreen || !monitor.isConnected) return;
            if (!decoded) continue;
            if ((needsPaint || candidate.id !== selectedTab.id) && candidate.screencast_url &&
                url.origin === location.origin && !hasPaint(image)) continue;
            if (candidate.id !== selectedTab.id) {
                if (pinnedTab || (!first && !canFollowTabs())) return;
                if (!openTabs.some(item => item.id === candidate.id && item.loaded_at === candidate.loaded_at)) continue;
                updateScreencastPanel(ui.latestTree, candidate.id, true);
            }
            const previous = viewport.querySelector('img');
            if (previous) previous.replaceWith(image);
            else viewport.append(image);
            placeholder.hidden = true;
            if (candidate.loaded_at) followedLoads.set(candidate.id, candidate.loaded_at);
            paintLivePreview(image);
            return;
        }
        if (!placeholder.hidden) placeholderTitle.textContent = tab.preview_url ? 'Waiting for screenshot'
            : tab.hook ? `Running ${tab.hook}…` : 'Loading page…';
    }

    // Reuse the already decoded frame while waiting for a saved preview.
    // A second image URL here would double the selected tab's frame traffic.
    function paintLivePreview(image) {
        if (!image || !selectedTab) return;
        const preview = jobTree.querySelector(`[data-task-id="${selectedTab.id}"] .task-preview.placeholder`);
        if (!preview) return;
        let canvas = preview.querySelector('canvas');
        if (!canvas) {
            canvas = document.createElement('canvas');
            canvas.width = 168;
            canvas.height = 104;
            preview.replaceChildren(canvas);
        }
        const scale = Math.max(canvas.width / image.naturalWidth, canvas.height / image.naturalHeight);
        const width = image.naturalWidth * scale;
        canvas.getContext('2d').drawImage(image, (canvas.width - width) / 2, 0, width, image.naturalHeight * scale);
    }

    function updateScreencastPanel(data, preferredId, decoded = false) {
        const previews = data.screencasts || [];
        const previous = selectedTab;
        const hasWork = options.showBrowser?.(data) ?? previews.length;
        screencastPanel.classList.toggle('visible', Boolean(hasWork));
        tabs.parentElement.hidden = !previews.length;
        // Reconcile by task ID, not URL, PID or tab position. Different
        // machines can be visiting the same address in different sessions.
        const buttons = new Map(Array.from(tabs.querySelectorAll('.tab'), button => [button.dataset.targetId, button]));
        openTabs = [];
        for (const tab of previews) {
            let button = buttons.get(tab.id);
            if (!button) {
                const group = screencastPanel.querySelector('.preview-tab-template').content.firstElementChild.cloneNode(true);
                button = group.querySelector('.tab');
                button.dataset.targetId = tab.id;
                tabs.append(group);
                picker.add(new Option('', tab.id));
            }
            buttons.delete(tab.id);
            // A collapsed job has no card to load its saved icon.
            // Share one probe with the card when the viewer expands it.
            const favicon = stableTaskMedia(tab, button).favicon_ready_src;
            if (favicon && button.firstChild.src !== favicon) {
                const icon = new Image(14, 14);
                icon.alt = '';
                icon.src = favicon;
                button.firstChild.replaceWith(icon);
            }
            // Collapsed rows skip the preview cache. Keep an early title we
            // already received while this tab's job was expanded.
            const title = tab.title === tab.url ? '' : tab.title;
            const label = (title || button.lastChild.textContent || formatUrl(tab.url)).replace(/^www\./i, '');
            if (button.lastChild.textContent !== label) {
                button.lastChild.textContent = label;
                button.nextElementSibling.setAttribute('aria-label', 'Hide preview for ' + label);
                picker.querySelector(`option[value="${tab.id}"]`).textContent = label;
            }
            button.title = tab.tooltip || tab.url;
            if (tab.id === preferredId) button.parentElement.hidden = false;
            if (!button.parentElement.hidden) openTabs.push(tab);
        }
        for (const button of buttons.values()) {
            followedLoads.delete(button.dataset.targetId);
            picker.querySelector(`option[value="${button.dataset.targetId}"]`).remove();
            button.parentElement.remove();
        }
        // A browser attaches to about:blank before navigation. An open tab
        // alone says nothing about which page has actually loaded.
        const inJob = openTabs.filter(tab => tab.job_id === ui.expandedJob);
        const candidates = inJob.length ? inJob : openTabs;
        const ready = candidates.reduce((latest, tab) => (tab.loaded_at || 0) > (latest?.loaded_at || 0) ? tab : latest, null);
        const previousTab = candidates.find(tab => tab.id === previous?.id);
        if (!openTabs.some(tab => tab.id === pinnedTab)) pinnedTab = null;
        selectedTab = openTabs.find(tab => tab.id === (preferredId || pinnedTab))
            || (placeholder.hidden && previousTab) || ready || previousTab || candidates[0];
        refreshFrame.disabled = !(selectedTab?.screencast_url || selectedTab?.preview_url);
        // Saved previews can outlive the capture, even while another tab is still running.
        if (pauseTask) pauseTask.disabled = !selectedTab?.action_url || !data.is_admin || selectedTab?.status !== 'started' || pausingTasks.has(selectedTab.id);
        for (const button of tabs.querySelectorAll('.tab')) {
            const active = button.dataset.targetId === selectedTab?.id;
            button.setAttribute('aria-selected', String(active));
            button.tabIndex = active ? 0 : -1;
        }
        if (selectedTab && selectedTab.id !== previous?.id) {
            const active = tabs.querySelector('[aria-selected=true]').parentElement;
            tabs.scrollLeft = active.offsetLeft - (tabs.clientWidth - active.offsetWidth) / 2;
            // The preview can advance between polls. Mirror its selection
            // without rebuilding the task cards or resetting scrolling.
            for (const tab of jobTree.querySelectorAll('.job-tabs .tab')) {
                tab.setAttribute('aria-selected', String(tab.parentNode.dataset.targetId === selectedTab.id));
            }
        }
        // The cache buster changes every poll. Only switching the capture
        // attempt should clear the decoded image and cancel an in-flight load.
        const sourceKey = selectedTab?.screencast_url
            ? new URL(selectedTab.screencast_url, location.href).searchParams.get('after') : selectedTab?.preview_url;
        const nextKey = selectedTab ? selectedTab.id + ':' + sourceKey : '';
        if (nextKey !== frameKey) {
            frameKey = nextKey;
            followUntil = performance.now() + 3000;
            lastTriedTab = selectedTab?.id;
            if (!decoded) {
                pendingFrame?.removeAttribute('src');
                pendingFrame = null;
                // Keep the last live frame under the same URL while its saved
                // screenshot is being transferred from the capture worker.
                if (!selectedTab?.preview_url || selectedTab.id !== previous?.id) {
                    showPlaceholder(selectedTab && !selectedTab.screencast_url ? 'Waiting for screenshot' : 'Connecting…');
                }
                if (selectedTab) loadScreencastFrame();
            }
        } else if (selectedTab && !selectedTab.preview_url) {
            // Don't wait for the next frame timer when another worker starts
            // painting while the selected tab is still preparing.
            const painting = candidates.find(tab => !tab.cover_url);
            if (painting && !pinnedTab && (!placeholder.hidden || viewport.querySelector('img[data-cover]'))) {
                loadScreencastFrame(painting);
            } else if ((selectedTab.loaded_at && !previous?.loaded_at) || (previous?.cover_url && !selectedTab.cover_url)) {
                loadScreencastFrame();
            }
        }
        if (!hasWork) return;
        if (selectedTab) {
            viewport.href = selectedTab.screencast_link;
            viewport.title = selectedTab.link_title || 'Open active task';
            omnibox.textContent = selectedTab.url;
            omnibox.href = selectedTab.admin_url || viewport.href;
            omnibox.title = selectedTab.url;
            return;
        }
        const target = previews.length ? {title: 'Open a live tab with +'} : options.placeholder?.(data);
        const url = target?.url;
        if (url) viewport.href = omnibox.href = url;
        else {
            viewport.removeAttribute('href');
            omnibox.removeAttribute('href');
        }
        viewport.title = omnibox.title = target?.linkTitle || '';
        omnibox.textContent = target?.label || 'Waiting for browser';
        showPlaceholder(target?.title || 'Waiting for browser', target?.finished);
    }

    // Pin the request to the displayed task. The viewer can switch tabs
    // while the PATCH is in flight, including between two visits to the same URL.
    pauseTask?.addEventListener('click', () => {
        if (pauseTask.disabled || !selectedTab) return;
        const id = selectedTab.id;
        pausingTasks.add(id);
        pauseTask.disabled = true;
        patchProgressItem(selectedTab.action_url, 'pause', null, pauseTask.title)
            .finally(() => pausingTasks.delete(id));
    });

    // These controls only change the viewer. The capture worker owns the
    // real browser session, including its current page and navigation history.
    picker.addEventListener('change', () => {
        const tab = ui.latestTree.screencasts?.find(item => item.id === picker.value);
        picker.selectedIndex = 0;
        if (tab) selectJob(tab.job_id, tab.id);
    });
    refreshFrame.addEventListener('click', () => loadScreencastFrame(selectedTab, true));
    tabs.addEventListener('click', event => {
        const close = event.target.closest('.close-preview');
        if (close) {
            close.parentElement.hidden = true;
            if (close.previousElementSibling.dataset.targetId === selectedTab?.id) {
                const index = openTabs.indexOf(selectedTab);
                const adjacent = openTabs[index + 1] || openTabs[index - 1];
                selectJob(adjacent?.job_id || '', adjacent?.id);
            } else updateScreencastPanel(ui.latestTree);
            return;
        }
        const button = event.target.closest('[role=tab]');
        if (!button) return;
        const tab = ui.latestTree.screencasts.find(item => item.id === button.dataset.targetId);
        if (tab) selectJob(tab.job_id, tab.id);
    });
    tabs.addEventListener('keydown', event => {
        const visible = Array.from(tabs.querySelectorAll('.preview-tab:not([hidden]) .tab'));
        const index = visible.indexOf(event.target);
        if (index < 0) return;
        const count = visible.length;
        const next = {ArrowLeft: (index + count - 1) % count, ArrowRight: (index + 1) % count, Home: 0, End: count - 1}[event.key];
        if (next == null) return;
        event.preventDefault();
        visible[next].focus({preventScroll: true});
        visible[next].click();
    });

    let frameOnScreen = false;
    // CDP frames arrive faster than the JSON poll. Refresh the visible frame
    // on its own cheap timer (one local file read per request), never while
    // collapsed, hidden, or still waiting on the previous frame.
    const screencastFrameMs = 1000;
    const screencastFrameInterval = setInterval(() => {
        if (!monitor.isConnected) {
            frameObserver.disconnect();
            clearInterval(screencastFrameInterval);
            return;
        }
        if (pendingFrame || !selectedTab || !frameOnScreen || !detailsVisible()) return;
        let next;
        if (openTabs.length > 1 && canFollowTabs() && (!placeholder.hidden || performance.now() >= followUntil)) {
            // Several workers may finish navigation together. Keep the
            // current view for its full turn before following a new load.
            const live = openTabs.filter(tab => tab.loaded_at);
            for (const tab of live) {
                if (followedLoads.get(tab.id) !== tab.loaded_at && (!next || tab.loaded_at > next.loaded_at)) next = tab;
            }
            if (next) {
                // A missing JPEG must not block the other loads. Rotation
                // below will revisit this tab while the cast is still live.
                followedLoads.set(next.id, next.loaded_at);
            } else if (selectedTab.screencast_url && live.length) {
                const index = live.findIndex(tab => tab.id === lastTriedTab);
                next = live[(index + 1) % live.length];
            }
            if (next) lastTriedTab = next.id;
        }
        loadScreencastFrame(next);
    }, screencastFrameMs);

    const frameObserver = new IntersectionObserver(([entry]) => {
        frameOnScreen = entry.isIntersecting && entry.intersectionRect.width > 0 && entry.intersectionRect.height > 0;
        if (frameOnScreen && selectedTab && !placeholder.hidden) loadScreencastFrame();
    }, {threshold: [0, 0.001]});
    frameObserver.observe(screencastPanel);

    jobTree.addEventListener('click', event => {
        const tab = event.target.closest('.job-tabs .tab');
        if (tab) selectJob(tab.closest('.job-item').dataset.jobId, tab.parentNode.dataset.targetId, true, true);
    });

    const byJob = new Map();
    const options = {
        onTree(data) {
            // Keep the icon even when the selected tab's job is collapsed.
            const visibleIds = new Set(data.active_jobs.flatMap(job => (job.active_tasks || []).map(task => task.id || task[0])));
            for (const tab of data.screencasts || []) visibleIds.add(tab.id);
            for (const id of taskMedia.keys()) {
                if (!visibleIds.has(id)) taskMedia.delete(id);
            }
            updateScreencastPanel(data);
        },
        onSelect(data, id) {
            pinnedTab = id;
            updateScreencastPanel(data, id);
        },
        get focusedTask() { return pinnedTab; },
        canSelectTask: id => ui.latestTree.screencasts?.some(item => item.id === id),
        preferredTask(id) {
            // Prefer a live tab over a saved screenshot, even if all tabs
            // for this job have been hidden in the browser.
            const matches = ui.latestTree.screencasts?.filter(item => item.job_id === id) || [];
            const live = matches.find(item => item.active && item.id === selectedTab?.id)
                || matches.find(item => item.active) || matches[0];
            return live?.id;
        },
        beforeRender(data) {
            byJob.clear();
                const active = new Map((data.screencasts || []).filter(tab => tab.active).map(tab => [tab.id, tab.job_id]));
                for (const button of tabs.querySelectorAll('.tab')) {
                    const id = active.get(button.dataset.targetId);
                    if (!id) continue;
                    if (!byJob.has(id)) byJob.set(id, []);
                    byJob.get(id).push(button);
                }
        },
        afterRender() {
            paintLivePreview(viewport.querySelector('img'));
        },
        preserveNode(current, next) {
            // Never detach a loaded image on a poll. Its URL only changes when the
            // progress API reports a new output; keep a successful fallback too.
            if (current.dataset.stableMedia && current.dataset.mediaUrl === next.dataset.mediaUrl) {
                if (current.tagName === 'A' && current.getAttribute('href') !== next.getAttribute('href')) {
                    current.setAttribute('href', next.getAttribute('href'));
                }
                return true;
            }
            return false;
        },
        headers() {
            const apiKey = (window.ARCHIVEBOX_API_KEY || '').trim();
            return apiKey ? {'X-ArchiveBox-API-Key': apiKey} : {};
        },
        liveRows: () => window.archiveboxLibraryLayout?.liveRows(),
        updateRows: rows => window.archiveboxLibraryLayout.updateRows(rows),
        reload(data, progressEndpoint) {
            // Load final results once, without interrupting opened files.
            const emptySnapshot = document.getElementById('snapshot-empty-state');
            return emptySnapshot && ['queued', 'started', 'paused'].includes(emptySnapshot.dataset.snapshotState)
                && data.scope?.snapshot_status === 'sealed'
                && data.scope.snapshot_id.replace(/-/g, '') === progressEndpoint.searchParams.get('snapshot_id')?.replace(/-/g, '');
        },
        showLastPing: false,
        taskParam: 'snapshot_id',
        jobParam: 'crawl_id',
        expandedParam: 'expanded_crawl',
        focusParam: 'focus_snapshot',
        moreParam: 'more_snapshots',
        staticIcon: url => url.pathname.startsWith('/favicons/'),
        detailsParams(params, metrics) {
            // Prefer saved screenshots on busy workers as soon as available.
            const rate = metrics?.throughput?.successful;
            if (rate == null || rate >= 3600 / 30) params.set('screenshots', '1');
        },
        stepIcon: step => step.status === 'noresults' ? '∅' : badgeIcons.get(step.plugin),
        stepClass: 'extractor-badge',
        stepListClass: 'extractor-list',
        diskTitle: 'Collection filesystem',
        storageMount: 'archive',
        sizeTitle: 'Estimated collection size from recorded snapshot sizes visible to your account.',
        rateLabel: 'URLs',
        rateKey: 'urls',
        unit: 'URL',
        throughputTitle: rate => `Last hour · ${rate.successful} URLs saved, ${rate.last_hour} attempts, ${rate.navigation_failures || 0} Chrome navigation failures. Last 30 minutes · ${rate.last_30_minutes} attempts.`,
        onMetrics(data) {
            updateFilesystemBackgroundJobs(data.filesystem_background_jobs);
            if (data.collection) document.dispatchEvent(new CustomEvent('archivebox:collection', {detail: data.collection}));
        },
        metrics(data, count, metricBadge) {
            metricBadge('indexing', data.indexing_active || data.indexing_queued ? `Indexing ${count(data.indexing_active)}${data.indexing_queued ? ` · ${count(data.indexing_queued)} queued` : ''}` : null,
                `Indexing: ${count(data.indexing_active)} active, ${count(data.indexing_queued)} queued.`);
        },
        statusTitle(data, hasWorkers, count) {
            if (data.total_workers == null) {
                return `Snapshots: ${count(data.snapshots_active)} active, ${count(data.snapshots_queued)} queued. Expand for live worker counts.`;
            }
            return `${hasWorkers ? 'Running' : data.orchestrator_running ? 'Idle' : 'Waiting for activity'}. Snapshots: ${count(data.snapshots_active)} active, ${count(data.snapshots_queued)} queued. Crawl Jobs: ${count(data.crawls_active)} active, ${count(data.crawls_queued)} queued. Downloads: ${count(data.downloads_active)} active, ${count(data.downloads_queued)} queued.${data.orchestrator_pid ? ` Runner PID ${data.orchestrator_pid}.` : ''}`;
        },
        showBrowser: data => data.active_crawls.length || data.crawls_queued || data.crawls_active || data.snapshots_queued || data.snapshots_active,
        placeholder(data) {
            const target = browserPlaceholder(data);
            const {snapshot, crawl} = target || {};
            return {
                title: target?.title,
                finished: snapshot,
                url: snapshot ? snapshot.view_url : crawl ? '/admin/crawls/crawl/' + crawl.id + '/change/' : '',
                linkTitle: snapshot ? 'Open snapshot' : crawl ? 'Open crawl admin' : '',
                label: snapshot ? snapshot.full_url || snapshot.url : crawl ? 'Crawl' + crawlJob(crawl) : 'Waiting for browser',
            };
        },
        totals: ['failed_snapshots', 'failed_tasks', 'totals_sampled_at', 'first_snapshot_at', 'crawl_output_size',
            'crawl_output_size_display', 'disk_bytes', 'disk_display', 'active_time', 'avg_snapshot_time', 'avg_snapshot_size', 'avg_snapshot_size_display'],
        renderJob: job => renderCrawl(job, byJob.get(job.id)),
        activity: data => `${data.snapshots_active || 0} snapshots processing, ${data.archiveresults_active || 0} extractors running`,
        overflow: hidden => renderOverflowNotes(hidden, 'crawl'),
        idle(data) {
            // Build the URL for recent crawls (last 24 hours)
            const yesterday = new Date(Date.now() - 24*60*60*1000).toISOString().split('T')[0];
            const recentUrl = '/admin/crawls/crawl/?created_at__gte=' + yesterday + '&o=-1';
            return `No active crawls (${data.crawls_queued || 0} pending, ${data.crawls_active || 0} started, <a href="${recentUrl}" style="color: light-dark(#175fa6, var(--blue));">${data.crawls_recent || 0} recent</a>)`;
        },
        read(data) {
            // Preserve the API shared by the native Activity view and the web monitor.
            if (data.active_crawls) badgeIcons = new Map(Object.entries(data.badge_icons || {}));
            for (const tab of data.screencasts || []) {
                tab.job_id = tab.crawl_id;
                tab.tooltip = 'Crawl #' + tab.crawl_id.slice(-8) + '\n' + tab.url;
                tab.action_url = '/api/v1/core/snapshot/' + tab.id;
                tab.link_title = 'Open active snapshot';
                if (data.is_admin && monitor.dataset.progressScope !== 'snapshot') tab.admin_url = '/admin/core/snapshot/' + tab.id + '/change/';
            }
            for (const crawl of data.active_crawls || []) {
                crawl.active_tasks = crawl.active_snapshots;
                crawl.total_tasks = Math.max(crawl.total_snapshots || 0, crawl.urls_count || 0);
                crawl.completed_tasks = crawl.completed_snapshots;
                crawl.failed_tasks = crawl.failed_snapshots;
            }
            return {
                ...data, storage: data.collection, active_jobs: data.active_crawls, queued_jobs: data.queued_crawls, hidden_jobs: data.hidden_crawls,
                jobs_active: data.crawls_active, jobs_queued: data.crawls_queued,
                tasks_active: data.snapshots_active, tasks_queued: data.snapshots_queued,
                steps_active: data.archiveresults_active, steps_queued: data.archiveresults_queued,
            };
        },
    };
    return options;
});
