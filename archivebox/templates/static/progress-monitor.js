(function() {
    const monitor = document.getElementById('progress-monitor');
    // Opening the files view can remove the panel before this deferred script runs.
    if (!monitor) return;
    // Only the embedded admin strip starts empty. Dedicated Activity and
    // snapshot pages need their controls even when the archive is idle.
    const hideWhenIdle = monitor.classList.contains('empty');
    const collapseBtn = document.getElementById('progress-collapse');
    const treeContainer = document.getElementById('tree-container');
    const crawlTree = document.getElementById('crawl-tree');
    const idleMessage = document.getElementById('idle-message');
    const screencastPanel = document.getElementById('screencast-panel');
    // Reuse the toolbar artwork without copying its interactive controls into each crawl.
    const cpuIcon = monitor.querySelector('#metric-cpu svg').innerHTML;
    const clockIcon = monitor.querySelector('#metric-io-delay svg').innerHTML;
    const diskIcon = monitor.querySelector('#metric-disk svg').innerHTML;
    const snapshotIcon = '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8L14 2Zm0 0v6h6M8 12h8m-8 4h6"/>';

    let pollInterval = null;
    let pollDelayMs = 1000;
    let latestMetrics = null;
    let latestCollection = null;
    let renderedMetricsSample = null;
    // Hook and capture timings come from the server's clock. Measure elapsed
    // time against it, not the browser's, which may run ahead or behind.
    let serverClockOffsetMs = 0;
    function serverNowMs() {
        return Date.now() + serverClockOffsetMs;
    }
    let idleTicks = 0;
    // The panel opens on every page as the viewer last left it; the page's own
    // default applies only until they first toggle it.
    const collapsedStorageKey = 'progress-monitor-collapsed';
    let isCollapsed = monitor.classList.contains('collapsed');
    function rememberCollapsed(collapsed) {
        try { localStorage.setItem(collapsedStorageKey, String(collapsed)); } catch (e) {}
    }
    const snapshotMedia = new Map();

    function getApiKey() {
        return (window.ARCHIVEBOX_API_KEY || '').trim();
    }

    function buildApiHeaders() {
        const headers = { 'Content-Type': 'application/json' };
        const apiKey = getApiKey();
        if (apiKey) headers['X-ArchiveBox-API-Key'] = apiKey;
        const csrfToken = getCSRFToken();
        if (csrfToken) headers['X-CSRFToken'] = csrfToken;
        return headers;
    }
    function getCSRFToken() {
        const input = document.querySelector('input[name="csrfmiddlewaretoken"]');
        if (input && input.value) return input.value;
        const cookie = document.cookie.split('; ').find(part => part.startsWith('csrftoken='));
        return cookie ? decodeURIComponent(cookie.slice('csrftoken='.length)) : '';
    }
    function escapeHtml(value) {
        return String(value ?? '').replace(/[&<>"']/g, char => ({
            '&': '&amp;',
            '<': '&lt;',
            '>': '&gt;',
            '"': '&quot;',
            "'": '&#39;',
        }[char]));
    }
    function escapeAttr(value) {
        return escapeHtml(value).replace(/`/g, '&#96;');
    }
    function stableSnapshotMedia(snapshot, tabButton, preview = !tabButton) {
        // The progress endpoint can briefly omit media URLs while ArchiveResult
        // rows settle. Keep displaying the last *loaded* image while probing
        // new URLs offscreen: an output URL may 404 until its capture finishes.
        const snapshotId = String(snapshot.id || '');
        const media = snapshotMedia.get(snapshotId) || {};
        if (snapshot.favicon_url && snapshot.favicon_url !== media.favicon_url) {
            media.favicon_url = snapshot.favicon_url;
            media.favicon_next_probe = 0;
            media.favicon_retry_delay = 5000;
        }
        if (preview && snapshot.preview_url) {
            if (snapshot.preview_url !== media.preview_url) {
                media.preview_url = snapshot.preview_url;
                media.preview_next_probe = 0;
                media.preview_retry_delay = 5000;
            }
            media.preview_link = snapshot.preview_link || media.preview_link;
        }
        if (snapshotId) snapshotMedia.set(snapshotId, media);
        probeSnapshotImage(media, 'favicon', tabButton);
        // Tabs and compact rows only need icons. Leave screenshot loading to the open view.
        if (preview) probeSnapshotImage(media, 'preview');
        return media;
    }
    function probeSnapshotImage(media, kind, tabButton) {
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
                const mirror = crawlTree.querySelector(`.crawl-tabs [data-target-id="${tabButton.dataset.targetId}"] .tab`);
                if (mirror) mirror.firstChild.replaceWith(probe.cloneNode());
            }
        };
        probe.onerror = function() {
            if (media[`${kind}_url`] !== url) return;
            media[`${kind}_probing`] = '';
            // A host with no earlier capture has nothing to retry. The
            // snapshot's own URL resets the probe as soon as it arrives.
            if (kind === 'favicon' && probeUrl.pathname.startsWith('/favicons/')) {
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
        if (!probeUrl.pathname.startsWith('/favicons/')) probeUrl.searchParams.set('progress_retry', String(Date.now()));
        probe.src = probeUrl.href;
    }
    function sameProgressNode(current, next) {
        if (current.nodeType !== next.nodeType) return false;
        if (current.nodeType !== Node.ELEMENT_NODE) return true;
        if (current.tagName !== next.tagName) return false;
        for (const key of ['crawlId', 'snapshotId', 'targetId', 'hookKey', 'stableMedia']) {
            if ((current.dataset[key] || next.dataset[key]) && current.dataset[key] !== next.dataset[key]) return false;
        }
        // SVG icons expose className as an SVGAnimatedString. classList
        // gives the same first token for HTML and SVG on every poll.
        return current.classList[0] === next.classList[0];
    }
    function reconcileProgressNode(current, next) {
        if (current.nodeType === Node.TEXT_NODE) {
            if (current.textContent !== next.textContent) current.textContent = next.textContent;
            return;
        }
        if (current.nodeType !== Node.ELEMENT_NODE) return;
        // Never detach a loaded image on a poll. Its URL only changes when the
        // progress API reports a new output; keep a successful fallback too.
        if (current.dataset.stableMedia && current.dataset.mediaUrl === next.dataset.mediaUrl) {
            if (current.tagName === 'A' && current.getAttribute('href') !== next.getAttribute('href')) {
                current.setAttribute('href', next.getAttribute('href'));
            }
            return;
        }
        for (const attr of Array.from(current.attributes)) {
            if (!next.hasAttribute(attr.name)) current.removeAttribute(attr.name);
        }
        for (const attr of Array.from(next.attributes)) {
            if (current.getAttribute(attr.name) !== attr.value) current.setAttribute(attr.name, attr.value);
        }
        reconcileProgressChildren(current, next);
    }
    function reconcileProgressChildren(current, next) {
        let position = 0;
        const nextNodes = Array.from(next.childNodes);
        while (position < nextNodes.length) {
            const nextChild = nextNodes[position];
            const child = current.childNodes[position];
            if (!child) {
                current.appendChild(nextChild);
            } else if (sameProgressNode(child, nextChild)) {
                reconcileProgressNode(child, nextChild);
            } else {
                const laterNext = nextNodes.slice(position + 1);
                const neededLater = laterNext.some(node => sameProgressNode(child, node));
                const separator = child.nodeType === Node.TEXT_NODE && !child.textContent.trim();
                const hasLaterMatch = (!neededLater || separator)
                    && Array.from(current.childNodes).slice(position + 1).some(node => sameProgressNode(node, nextChild));
                if (neededLater && !hasLaterMatch) {
                    // A new optional node (such as a favicon) precedes the old
                    // one. Insert it without detaching the old loaded image.
                    current.insertBefore(nextChild, child);
                } else if (hasLaterMatch) {
                    // Remove the obsolete node and retry this position. Whitespace
                    // or another keyed row may still precede the matching node.
                    child.remove();
                    continue;
                } else {
                    child.replaceWith(nextChild);
                }
            }
            position += 1;
        }
        while (current.childNodes.length > position) current.lastChild.remove();
    }
    function replaceCrawlTree(html) {
        const template = document.createElement('template');
        template.innerHTML = html;
        reconcileProgressChildren(crawlTree, template.content);
    }
    window.failedProgressImage = function(img) {
        const snapshotId = img.closest('.snapshot-item')?.dataset.snapshotId;
        const media = snapshotMedia.get(snapshotId);
        if (media) {
            for (const kind of ['favicon', 'preview']) {
                if (media[`${kind}_ready_src`] === img.src) {
                    media[`${kind}_ready_url`] = '';
                    media[`${kind}_ready_src`] = '';
                    media[`${kind}_next_probe`] = 0;
                }
            }
        }
        const preview = img.closest('.snapshot-preview');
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

    let badgeIcons = new Map();

    function formatDuration(seconds) {
        seconds = Math.max(0, Math.floor(seconds || 0));
        const hours = Math.floor(seconds / 3600);
        const minutes = Math.floor((seconds % 3600) / 60);
        const secs = seconds % 60;
        if (hours > 0) return `${hours}hr ${minutes}m ${secs}s`;
        if (minutes > 0) return `${minutes}m ${secs}s`;
        return `${secs}s`;
    }

    function crawlDuration(seconds, exact = false) {
        if (seconds == null) return '…';
        // Keep the elapsed time compact without rounding down a custom limit.
        for (const [unit, size] of [['d', 86400], ['hr', 3600], ['m', 60]]) {
            if (seconds >= size && (!exact || seconds % size === 0)) return Math.floor(seconds / size) + unit;
        }
        return Math.floor(seconds) + 's';
    }

    function durationText(startedAt) {
        const startedMs = Date.parse(startedAt || '');
        if (!Number.isFinite(startedMs)) return '';
        return formatDuration((serverNowMs() - startedMs) / 1000);
    }

    function renderStatusBadge(status = 'unknown') {
        // The progress bar already indicates a running capture.
        if (status === 'started') return '';
        return `<span class="status-badge ${escapeAttr(status)}">${escapeHtml(status)}</span>`;
    }

    const relativeDate = new Intl.RelativeTimeFormat(undefined, {numeric: 'auto', style: 'short'});
    const localDate = new Intl.DateTimeFormat(undefined, {dateStyle: 'medium', timeStyle: 'medium'});
    const dateUnits = [
        ['year', 365 * 86400], ['month', 30 * 86400], ['week', 7 * 86400],
        ['day', 86400], ['hour', 3600], ['minute', 60], ['second', 1],
    ];

    function relativeCreatedAt(createdMs) {
        const seconds = (createdMs - serverNowMs()) / 1000;
        const [unit, size] = dateUnits.find(([, size]) => Math.abs(seconds) >= size) || dateUnits.at(-1);
        return relativeDate.format(Math.trunc(seconds / size), unit);
    }

    function renderDurationBadge(startedAt) {
        const text = durationText(startedAt);
        if (!text) return '';
        return `<span class="duration-badge" data-started-at="${escapeAttr(startedAt)}" title="Duration">${escapeHtml(text)}</span>`;
    }

    // Hooks run from under a second to many minutes. A log scale keeps both
    // ends distinguishable; anything past five minutes simply hits the cap.
    const hookScaleMaxSeconds = 300;
    function hookWidthScale(seconds) {
        return Math.min(1, Math.log1p(Math.max(0, seconds)) / Math.log1p(hookScaleMaxSeconds));
    }

    // One identity per hook within its snapshot or crawl setup, the same whether
    // its row came from the Process or the ArchiveResult, so each hook keeps one
    // badge node across polls and never inherits another hook's cell.
    function hookKeyFor(scopeId, extractor) {
        return `${scopeId}|${extractor.plugin || ''}|${extractor.label || extractor.hook_name || ''}`;
    }

    // A hook's duration only ever grows. Running hooks are extrapolated between
    // polls, so a finish is seen up to a poll late and its recorded span is a
    // little shorter than what was already shown: keep the longest shown.
    const hookSeconds = new Map();
    function shownHookSeconds(hookKey, seconds) {
        const shown = Math.max(hookSeconds.get(hookKey) || 0, seconds);
        hookSeconds.set(hookKey, shown);
        return shown;
    }

    // Badges keep the slot they first appeared in: unseen hooks are appended in
    // execution order (hook names start with their run priority), never inserted.
    const hookOrder = new Map();
    let nextHookOrder = 0;
    function orderedHooks(scopeId, extractors) {
        const keyed = extractors.map((extractor) => ({extractor, key: hookKeyFor(scopeId, extractor)}));
        keyed.filter(({key}) => !hookOrder.has(key))
            .sort((a, b) => (a.extractor.hook_name || a.extractor.plugin || '').localeCompare(b.extractor.hook_name || b.extractor.plugin || ''))
            .forEach(({key}) => hookOrder.set(key, nextHookOrder++));
        return keyed.sort((a, b) => hookOrder.get(a.key) - hookOrder.get(b.key));
    }

    function pruneHookState() {
        const scopes = new Set(Array.from(crawlTree.querySelectorAll('.extractor-list[data-hook-scope]'), (list) => list.dataset.hookScope));
        for (const state of [hookSeconds, hookOrder]) {
            for (const hookKey of state.keys()) {
                if (!scopes.has(hookKey.split('|')[0])) state.delete(hookKey);
            }
        }
    }

    function hookSecondsText(seconds) {
        // formatDuration floors to whole seconds; most hooks finish in less.
        return seconds < 10 ? `${Math.max(0, seconds).toFixed(1)}s` : formatDuration(seconds);
    }

    // While running, count whole seconds so the tick reads steadily.
    function hookCellTime(seconds, running) {
        return running && seconds < 10 ? `${Math.floor(seconds)}s` : hookSecondsText(seconds);
    }

    function hookTimingTitle(baseTitle, seconds, running, timeout) {
        if (running) return `${baseTitle}\nrunning ${hookSecondsText(seconds)}${timeout ? ` of ${timeout}s timeout` : ''}`;
        return `${baseTitle}\ntook ${hookSecondsText(seconds)}`;
    }

    function updateDurationBadges() {
        for (const date of crawlTree.querySelectorAll('time[data-created-ms]')) {
            const text = relativeCreatedAt(Number(date.dataset.createdMs));
            if (date.textContent !== text) date.textContent = text;
        }
        document.querySelectorAll('#progress-monitor .duration-badge[data-started-at]').forEach((badge) => {
            const text = durationText(badge.dataset.startedAt);
            if (text) badge.textContent = text;
        });
        // Running hooks grow every tick from their start time, between polls.
        document.querySelectorAll('#progress-monitor .extractor-badge[data-started-at]').forEach((badge) => {
            const startedMs = Date.parse(badge.dataset.startedAt);
            if (!Number.isFinite(startedMs)) return;
            const seconds = shownHookSeconds(badge.dataset.hookKey, (serverNowMs() - startedMs) / 1000);
            badge.style.setProperty('--hook-scale', hookWidthScale(seconds).toFixed(3));
            const time = badge.querySelector('.badge-time');
            if (time) time.textContent = hookCellTime(seconds, true);
            badge.title = hookTimingTitle(badge.dataset.hookTitle || '', seconds, true, Number(badge.dataset.timeout) || 0);
        });
    }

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

    const tabs = screencastPanel.querySelector('.tabs');
    const picker = screencastPanel.querySelector('.open-preview select');
    const refreshFrame = screencastPanel.querySelector('.refresh-frame');
    const pauseSnapshot = screencastPanel.querySelector('.pause-snapshot');
    const pausingSnapshots = new Set();
    let openTabs = [];
    const omnibox = screencastPanel.querySelector('.omnibox');
    const viewport = screencastPanel.querySelector('.viewport');
    const placeholder = viewport.querySelector('.screencast-placeholder');
    const placeholderTitle = placeholder.querySelector('.screencast-placeholder-title');
    let latestTree;
    let expandedCrawl = 'auto';
    let settingsCrawl = '';
    let selectedTab;
    let pinnedTab;
    let frameKey = '';
    let pendingFrame;
    let followUntil = 0;
    let lastTriedTab;
    const followedLoads = new Map();
    const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)');

    function useScreenshots() {
        // Prefer saved screenshots on busy collections as soon as available.
        const rate = latestMetrics?.throughput?.successful;
        return rate == null || rate >= 3600 / 30;
    }

    function canFollowTabs() {
        return !pinnedTab && (!expandedCrawl || expandedCrawl === 'auto') && !reducedMotion.matches
            && !screencastPanel.matches(':hover, :focus-within');
    }

    function showPlaceholder(title, finished = false) {
        viewport.querySelector('img')?.remove();
        placeholder.hidden = false;
        placeholder.classList.toggle('finished', Boolean(finished));
        placeholderTitle.textContent = title;
    }

    // An attached Chrome target can send valid JPEGs of its initial background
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
        // collection still needs fresh frames until a screenshot replaces it.
        const current = viewport.querySelector('img');
        if (!refresh && tab.preview_url && current?.dataset.previewUrl === tab.preview_url) return;
        const needsPaint = !placeholder.hidden || Boolean(current?.dataset.cover);
        const first = needsPaint && !refresh && !pinnedTab;
        const candidates = [tab];
        if (first) {
            candidates.push(...openTabs.filter(other => other.id !== tab.id &&
                (!expandedCrawl || expandedCrawl === 'auto' || other.crawl_id === tab.crawl_id)));
            // Give navigating tabs a chance before probing page covers.
            candidates.sort((a, b) => Number(Boolean(a.cover_url)) - Number(Boolean(b.cover_url)));
        }
        // Decode one at a time and stop on first paint. A tab click or a new
        // capture invalidates the outstanding request, even after A → B → A.
        for (const candidate of candidates) {
            // The first frames are often identical blank JPEGs for every
            // tab. Try the worker's early cover once per attempt, then keep
            // sampling the selected tab until the actual page paints.
            const media = snapshotMedia.get(candidate.id);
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
                updateScreencastPanel(latestTree, candidate.id, true);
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
        const preview = crawlTree.querySelector(`[data-snapshot-id="${selectedTab.id}"] .snapshot-preview.placeholder`);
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
        const hasWork = data.active_crawls.length || data.crawls_queued || data.crawls_active || data.snapshots_queued || data.snapshots_active;
        screencastPanel.classList.toggle('visible', Boolean(hasWork));
        tabs.parentElement.hidden = !previews.length;
        // Reconcile by snapshot ID, not URL, PID or tab position. Different
        // machines can be visiting the same address in different personas.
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
            // A collapsed crawl has no card to load its archived icon.
            // Share one probe with the card when the viewer expands it.
            const favicon = stableSnapshotMedia(tab, button).favicon_ready_src;
            if (favicon && button.firstChild.src !== favicon) {
                const icon = new Image(14, 14);
                icon.alt = '';
                icon.src = favicon;
                button.firstChild.replaceWith(icon);
            }
            // Collapsed rows skip the preview cache. Keep an early title we
            // already received while this tab's crawl was expanded.
            const title = tab.title === tab.url ? '' : tab.title;
            const label = (title || button.lastChild.textContent || formatUrl(tab.url)).replace(/^www\./i, '');
            if (button.lastChild.textContent !== label) {
                button.lastChild.textContent = label;
                button.nextElementSibling.setAttribute('aria-label', 'Hide preview for ' + label);
                picker.querySelector(`option[value="${tab.id}"]`).textContent = label;
            }
            button.title = 'Crawl #' + tab.crawl_id.slice(-8) + '\n' + tab.url;
            if (tab.id === preferredId) button.parentElement.hidden = false;
            if (!button.parentElement.hidden) openTabs.push(tab);
        }
        for (const button of buttons.values()) {
            followedLoads.delete(button.dataset.targetId);
            picker.querySelector(`option[value="${button.dataset.targetId}"]`).remove();
            button.parentElement.remove();
        }
        // Chrome attaches to about:blank before navigation. An open tab
        // alone says nothing about which page has actually loaded.
        const inCrawl = openTabs.filter(tab => tab.crawl_id === expandedCrawl);
        const candidates = inCrawl.length ? inCrawl : openTabs;
        const ready = candidates.reduce((latest, tab) => (tab.loaded_at || 0) > (latest?.loaded_at || 0) ? tab : latest, null);
        const previousTab = candidates.find(tab => tab.id === previous?.id);
        if (!openTabs.some(tab => tab.id === pinnedTab)) pinnedTab = null;
        selectedTab = openTabs.find(tab => tab.id === (preferredId || pinnedTab))
            || (placeholder.hidden && previousTab) || ready || previousTab || candidates[0];
        refreshFrame.disabled = !(selectedTab?.screencast_url || selectedTab?.preview_url);
        // Saved previews can outlive the capture, even while another tab is still running.
        pauseSnapshot.disabled = !data.is_admin || selectedTab?.status !== 'started' || pausingSnapshots.has(selectedTab.id);
        for (const button of tabs.querySelectorAll('.tab')) {
            const active = button.dataset.targetId === selectedTab?.id;
            button.setAttribute('aria-selected', String(active));
            button.tabIndex = active ? 0 : -1;
        }
        if (selectedTab && selectedTab.id !== previous?.id) {
            const active = tabs.querySelector('[aria-selected=true]').parentElement;
            tabs.scrollLeft = active.offsetLeft - (tabs.clientWidth - active.offsetWidth) / 2;
            // The preview can advance between polls. Mirror its selection
            // without rebuilding the snapshot cards or resetting scrolling.
            for (const tab of crawlTree.querySelectorAll('.crawl-tabs .tab')) {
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
            viewport.title = 'Open active snapshot';
            omnibox.textContent = selectedTab.url;
            omnibox.href = data.is_admin && monitor.dataset.progressScope !== 'snapshot'
                ? '/admin/core/snapshot/' + selectedTab.id + '/change/' : viewport.href;
            omnibox.title = selectedTab.url;
            return;
        }
        const target = previews.length ? {title: 'Open a live tab with +'} : browserPlaceholder(data);
        const finished = target?.snapshot;
        const crawl = target?.crawl;
        const url = finished ? target.snapshot.view_url : crawl ? '/admin/crawls/crawl/' + crawl.id + '/change/' : '';
        if (url) viewport.href = omnibox.href = url;
        else {
            viewport.removeAttribute('href');
            omnibox.removeAttribute('href');
        }
        viewport.title = omnibox.title = finished ? 'Open snapshot' : crawl ? 'Open crawl admin' : '';
        omnibox.textContent = finished ? target.snapshot.full_url || target.snapshot.url
            : crawl ? 'Crawl' + crawlJob(crawl) : 'Waiting for browser';
        showPlaceholder(target?.title || 'Waiting for browser', finished);
    }

    function selectCrawl(id, tabId, fromTree = false) {
        if (focusSnapshot !== tabId) focusSnapshot = '';
        pinnedTab = tabId;
        const changed = id !== expandedCrawl;
        expandedCrawl = id;
        updateScreencastPanel(latestTree, tabId);
        if (changed) {
            settingsCrawl = '';
            expandedSnapshotBucket = '';
            expansionFocus = null;
        }
        if (changed || fromTree) renderTree(latestTree);
        if (changed) fetchProgress();
        // Keep the clicked row in place. Only the browser needs to scroll
        // the tree to a different crawl when selection starts on the right.
        if (tabId && !fromTree) {
            const card = crawlTree.querySelector('[data-crawl-id="' + id + '"]');
            if (card) treeContainer.scrollTop += card.getBoundingClientRect().top - treeContainer.getBoundingClientRect().top;
        }
    }

    // Pin the request to the displayed snapshot. The viewer can switch tabs
    // while the PATCH is in flight, including between two visits to the same URL.
    pauseSnapshot.addEventListener('click', () => {
        if (pauseSnapshot.disabled || !selectedTab) return;
        const id = selectedTab.id;
        pausingSnapshots.add(id);
        pauseSnapshot.disabled = true;
        patchProgressItem(`/api/v1/core/snapshot/${id}`, 'pause', null, 'Pause snapshot')
            .finally(() => pausingSnapshots.delete(id));
    });

    // These controls only change the viewer. The capture worker owns the
    // real Chrome session, including its current page and navigation history.
    picker.addEventListener('change', () => {
        const tab = latestTree.screencasts?.find(item => item.id === picker.value);
        picker.selectedIndex = 0;
        if (tab) selectCrawl(tab.crawl_id, tab.id);
    });
    refreshFrame.addEventListener('click', () => loadScreencastFrame(selectedTab, true));
    tabs.addEventListener('click', event => {
        const close = event.target.closest('.close-preview');
        if (close) {
            close.parentElement.hidden = true;
            if (close.previousElementSibling.dataset.targetId === selectedTab?.id) {
                const index = openTabs.indexOf(selectedTab);
                const adjacent = openTabs[index + 1] || openTabs[index - 1];
                selectCrawl(adjacent?.crawl_id || '', adjacent?.id);
            } else updateScreencastPanel(latestTree);
            return;
        }
        const button = event.target.closest('[role=tab]');
        if (!button) return;
        const tab = latestTree.screencasts.find(item => item.id === button.dataset.targetId);
        if (tab) selectCrawl(tab.crawl_id, tab.id);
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

    function renderExtractor(extractor, hookKey) {
        const status = extractor.status || 'queued';
        // Result rows name the hook without its extension (…daemon.bg), process rows with it.
        const background = /\.bg(\.|$)/.test(extractor.hook_name || '');
        // A running hook's icon is a CSS spinner; every glyph fits one fixed slot.
        const icon = status === 'started' ? '' :
                    status === 'succeeded' ? '✓' :
                    status === 'failed' ? '✕' :
                    status === 'backoff' ? '↻' :
                    status === 'skipped' ? '–' :
                    status === 'noresults' ? '∅' : (badgeIcons.get(extractor.plugin) || '•');
        const href = extractor.output_url || extractor.admin_url || '';
        const hrefAttr = href ? ` href="${escapeAttr(href)}"` : '';
        const baseTitle = (extractor.output_path
            ? `${extractor.plugin || 'output'}: ${extractor.output_path}`
            : `${extractor.plugin || 'hook'}${extractor.hook_name ? `: ${extractor.hook_name}` : ''}`)
            + (extractor.navigation_error ? `\nPage load failed · ${extractor.navigation_error}` : '')
            + (status === 'started' && extractor.pid ? `\npid ${extractor.pid}` : '');
        const startedMs = status === 'started' ? Date.parse(extractor.started_at || '') : NaN;
        const running = Number.isFinite(startedMs);
        const rawSeconds = running ? (serverNowMs() - startedMs) / 1000 : extractor.elapsed;
        const timed = typeof rawSeconds === 'number';
        const seconds = timed ? shownHookSeconds(hookKey, rawSeconds) : null;
        const title = timed ? hookTimingTitle(baseTitle, seconds, running, extractor.timeout) : baseTitle;
        const timingAttrs = (timed ? ` style="--hook-scale: ${hookWidthScale(seconds).toFixed(3)};"` : '')
            + (running ? ` data-started-at="${escapeAttr(extractor.started_at)}" data-hook-title="${escapeAttr(baseTitle)}" data-timeout="${escapeAttr(extractor.timeout || '')}"` : '');

        // Always an <a> (a plain one without href) so a hook's node is never
        // swapped for another element when its output link appears.
        return `<a class="extractor-badge ${status}${extractor.dependent ? ' dependent' : ''}${background ? ' bg' : ''}" data-hook-key="${escapeAttr(hookKey)}"${hrefAttr} title="${escapeAttr(title)}"${timingAttrs}><span class="badge-icon">${icon}</span><span class="badge-label">${escapeHtml(extractor.label || extractor.plugin || 'unknown')}</span><span class="badge-time">${timed ? hookCellTime(seconds, running) : ''}</span><span class="badge-bar"></span></a>`;
    }

    function renderExtractorList(scopeId, extractors) {
        return `<div class="extractor-list" data-hook-scope="${escapeAttr(scopeId)}">${orderedHooks(scopeId, extractors).map(({extractor, key}) => renderExtractor(extractor, key)).join('')}</div>`;
    }

    let expandedSnapshot = '';
    let focusSnapshot = '';
    const retryDate = new Intl.RelativeTimeFormat(undefined, {numeric: 'always'});

    function retryLabel(until) {
        const seconds = Math.ceil((until - serverNowMs()) / 1000);
        if (seconds <= 0) return 'queued';
        // Keep day-level precision for the default rule's 4- and 16-day waits.
        const [unit, size] = dateUnits.find(([unit, size]) => unit !== 'week' && seconds >= size);
        return 'Retry ' + retryDate.format(Math.round(seconds / size), unit);
    }

    function rateLimitLabel(until) {
        const seconds = Math.ceil((until - serverNowMs()) / 1000);
        if (seconds <= 0) return 'queued';
        const [unit, suffix] = seconds >= 86400 ? [86400, 'd'] : seconds >= 3600 ? [3600, 'h'] : seconds >= 60 ? [60, 'm'] : [1, 's'];
        return `Rate limited - ${Math.round(seconds / unit)}${suffix}`;
    }

    // Both views share the server clock and existing tick. Never poll for an ETA.
    function updateRateLimitBadges() {
        document.querySelectorAll('[data-rate-limited-until], [data-retry-at]').forEach(badge => {
            const label = badge.dataset.retryAt ? retryLabel(badge.dataset.retryAt) : rateLimitLabel(badge.dataset.rateLimitedUntil);
            if (label === 'queued') {
                badge.removeAttribute('data-rate-limited-until');
                badge.removeAttribute('data-retry-at');
                badge.removeAttribute('title');
            }
            if (badge.textContent !== label) badge.textContent = label;
        });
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
            return `<a class="snapshot-retry" href="/admin/core/snapshot/${escapeAttr(id)}/change/"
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
            ? `<button class="cancel-item-btn" data-cancel-type="snapshot" data-snapshot-id="${snapshot.id}" data-label="✕" title="Cancel snapshot">✕</button>`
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
        const compact = isIdleQueued || isInterruptedWaiting || (collapsible && expandedSnapshot !== snapshot.id);
        const media = stableSnapshotMedia(snapshot, null, !compact);
        const faviconHtml = media.favicon_ready_src
            ? `<img class="snapshot-favicon" data-stable-media="favicon" data-media-url="${escapeAttr(media.favicon_ready_url)}" src="${escapeAttr(media.favicon_ready_src)}" alt="" decoding="async" loading="lazy" onload="this.dataset.loaded='1'" onerror="failedProgressImage(this)">`
            : '';
        const icon = faviconHtml || `<span class="snapshot-favicon">${statusIcon}</span>`;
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
            <div class="snapshot-item queued-compact" data-snapshot-id="${escapeAttr(snapshot.id || '')}">
                <div class="snapshot-header parallel">
                    <a class="snapshot-header-link" href="${adminUrl}" title="${escapeAttr(queuedTooltip)}">
                        <span class="snapshot-queued-icon"></span>
                        ${icon}
                        <span class="snapshot-queued-label">${queuedLabel}</span>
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
            const toggle = `<button type="button" class="snapshot-toggle" aria-expanded="false" title="${escapeAttr(urlText + '\n' + detail)}">
                ${icon}
                <span class="snapshot-title">${escapeHtml(urlText.replace(/^https?:\/\//, ''))}</span>
                ${snapshot.depth >= 1 ? `<span>Depth ${snapshot.depth}</span>` : ''}
                <span class="snapshot-stage ${snapshot.navigation_error ? 'error' : work ? 'running' : ''}">${escapeHtml(stage)}</span>
                <span class="hook-progress" title="Finished hooks">${settled}/${total || '…'}</span>
                <span class="progress-bar-container"><span class="progress-bar snapshot" style="width:${snapshot.progress || 0}%"></span></span>
            </button>`;
            return `<div class="snapshot-item" data-snapshot-id="${escapeAttr(snapshot.id)}">
                <div class="snapshot-header parallel">${toggle}${snapshotDurationHtml || '<span class="duration-badge"></span>'}${cancelBtn}</div>
            </div>`;
        }
        const previewSrc = media.preview_ready_src || media.favicon_ready_src;
        const previewMediaUrl = media.preview_ready_src ? media.preview_ready_url : media.favicon_ready_url;
        const previewHtml = previewSrc
            ? `<a class="snapshot-preview" data-stable-media="preview" data-media-url="${escapeAttr(previewMediaUrl)}" href="${escapeAttr(media.preview_link || snapshot.view_url || adminUrl)}" title="Open snapshot output"><img src="${escapeAttr(previewSrc)}" alt="" decoding="async" loading="lazy" onload="this.dataset.loaded='1'" onerror="failedProgressImage(this)"><span class="snapshot-preview-loading">▤</span></a>`
            : `<a class="snapshot-preview placeholder" data-stable-media="placeholder" href="${escapeAttr(snapshot.view_url || adminUrl)}" title="Open snapshot">${statusIcon}</a>`;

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
            <div class="snapshot-item" data-snapshot-id="${escapeAttr(snapshot.id || '')}" data-status="${escapeAttr(snapshotBadge)}">
                <div class="snapshot-header">
                    ${collapsible ? `<button type="button" class="snapshot-toggle" aria-expanded="true" aria-label="Collapse hooks"></button>` : ''}
                    ${previewHtml}
                    <a class="snapshot-header-link" href="${adminUrl}">
                        <div class="snapshot-info">
                            <div class="snapshot-title-line">
                                ${faviconHtml}
                                <span class="snapshot-title ${titleText === urlText ? 'snapshot-url' : ''}" title="${escapeAttr(titleText)}">${escapeHtml(titleText)}</span>
                                ${snapshotPidHtml}
                                ${snapshotDurationHtml}
                            </div>
                            ${titleText !== urlText ? `<div class="snapshot-url">${escapeHtml(urlText)}</div>` : ''}
                            <div class="snapshot-meta${snapshot.total_plugins > 0 ? ' extractor-count' : ''}">
                                ${snapshot.navigation_error && !isInterrupted ? `<strong>Page load failed · ${escapeHtml(snapshot.navigation_error)}</strong> · ` : ''}${snapshotMeta}
                            </div>
                        </div>
                        ${renderStatusBadge(snapshotBadge)}
                    </a>
                    ${cancelBtn}
                </div>
                <div class="snapshot-progress">
                    <div class="progress-bar-container">
                        <div class="progress-bar snapshot ${((processOnly && runningProcessCount > 0) || (snapshot.status === 'started' && !isInterrupted && (snapshot.progress || 0) === 0)) ? 'indeterminate' : ''}"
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
        return `<button type="button" class="crawl-action-btn pause-item-btn" data-crawl-action="${action}" data-crawl-id="${crawl.id}"
            data-label="${icon}" title="${title}" aria-label="${escapeAttr(title + crawlJob(crawl))}">${icon}</button>`;
    }

    function renderCrawl(crawl, crawlTabs) {
        const expanded = expandedCrawl === 'auto' ? !crawl.collapsed : expandedCrawl === crawl.id;
        const adminUrl = `/admin/crawls/crawl/${crawl.id || 'unknown'}/change/`;
        const adminFieldUrl = (fieldName) => `${adminUrl}#id_${fieldName}`;
        const crawlBadge = (icon, value, href, title, style = '', label = '') => {
            const tag = href ? 'a' : 'span';
            const hrefAttr = href ? ` href="${escapeAttr(href)}"` : '';
            const symbol = icon ? `<svg viewBox="0 0 24 24" aria-hidden="true">${icon}</svg>` : '';
            return `<${tag} class="crawl-badge ${style}"${hrefAttr} title="${escapeAttr(title)}" aria-label="${escapeAttr(title + ': ' + value)}">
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
            ? `<button class="cancel-item-btn" data-cancel-type="crawl" data-crawl-id="${crawl.id}" data-label="✕" title="Cancel crawl">✕</button>`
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
        const toggle = `<button type="button" class="crawl-toggle" aria-expanded="${expanded}" aria-label="${expanded ? 'Collapse' : 'Expand'} ${name}"></button>`;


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
                <div class="snapshot-item crawl-setup">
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
                warningHtml = `<div class="crawl-queued">
                    <span class="snapshot-queued-icon"></span><a class="snapshot-queued-label" href="${escapeAttr(adminUrl)}">${escapeHtml(seed)}</a>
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
            crawl.active_time != null ? crawlBadge(clockIcon, crawlDuration(crawl.active_time), '', 'Time with at least one capture running') : '',
        ].join('') : '';
        const urls = crawlBadge('', currentUrlCount, adminFieldUrl('max_urls'), 'URLs in crawl · Edit max URLs', '', 'URLs');
        const urlLimit = limitBadge('', 'max_urls', 'Edit max URLs', currentUrlCount, crawl.max_urls, crawl.max_urls);
        const timeLimit = limitBadge(clockIcon, 'crawl_timeout', `Edit max crawl time · ${crawlDuration(elapsed)} elapsed including waits`,
            elapsed, timeout, crawlDuration(timeout, true), pace);
        const averageTime = avgTime != null ? crawlBadge(clockIcon, `${avgTime < 3600 ? Math.round(avgTime) + 's' : crawlDuration(avgTime)}/URL`,
            '', 'Average active capture time per completed snapshot', '', 'AVG') : '';
        const diskLimit = limitBadge(diskIcon, 'crawl_max_size', `Edit max crawl size · ${crawl.disk_display || crawl.crawl_output_size_display} used`,
            crawl.disk_bytes ?? crawl.crawl_output_size, crawl.max_crawl_size, crawl.max_crawl_size_display, crawl.avg_snapshot_size);
        const averageSize = done && crawl.avg_snapshot_size != null ? crawlBadge(snapshotIcon, `${crawl.avg_snapshot_size_display}/URL`,
            '', 'Average disk usage per completed snapshot', '', 'AVG') : '';
        const snapshotLimit = limitBadge(snapshotIcon, 'snapshot_max_size', `Edit max snapshot size · ${crawl.avg_snapshot_size_display} average · ${crawl.max_snapshot_size_display} limit per URL`,
            crawl.avg_snapshot_size, crawl.max_snapshot_size, `${crawl.max_snapshot_size_display}/URL`);
        const usage = (label, total, average) => {
            const pairs = [total, average].filter(Boolean).map(pair => `<span>${pair}</span>`).join('');
            return pairs ? `<span class="crawl-usage" role="group" aria-label="${label}">${pairs}</span>` : '';
        };
        const crawlBadges = hasSettings ? [
            resources ? `<span class="crawl-resources" role="group" aria-label="Crawl resource usage">${resources}</span>` : '',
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
        const strip = showTabs ? `<div class="tabs crawl-tabs" role="tablist" aria-label="${name} tabs">
            ${crawlTabs.map(button => `<div class="preview-tab" role="presentation" data-target-id="${button.dataset.targetId}">
                <button type="button" role="tab" class="tab" aria-selected="${button.getAttribute('aria-selected')}"
                    title="${escapeAttr(button.title)}" aria-controls="${viewport.id}">${button.innerHTML}</button>
            </div>`).join('')}
        </div>` : '';

        return `
            <div class="crawl-item ${expanded ? 'expanded' : 'compact'} ${escapeAttr(crawl.status)}" data-crawl-id="${crawl.id || 'unknown'}">
                <div class="crawl-header">
                    ${toggle}
                    <div class="crawl-header-link">
                        <div class="crawl-info">
                            <a class="crawl-label crawl-title-link" href="${escapeAttr(adminUrl)}" title="${name}&#10;${details}" aria-label="${name}"><strong>Crawl<span>${escapeHtml(job)}</span></strong><span>${escapeHtml(source)}</span></a>
                            ${strip}
                            <div class="crawl-stats">
                                ${status}
                                ${statsHtml}
                                ${createdHtml}
                            </div>
                            <div class="crawl-actions">
                                ${hasSettings ? `<button type="button" class="crawl-settings" aria-label="Crawl settings" title="Crawl settings" aria-expanded="${settingsCrawl === crawlId}">
                                    <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 7h3m6 0h9M3 17h9m6 0h3"/><circle cx="9" cy="7" r="3"/><circle cx="15" cy="17" r="3"/></svg>
                                </button>` : ''}
                                ${actions}
                            </div>
                        </div>
                        ${hasSettings ? `<div class="crawl-badges">${crawlBadges}</div>` : ''}
                    </div>
                </div>
                <div class="crawl-progress">
                    <div class="progress-bar-container">
                        <div class="progress-bar crawl ${crawl.status === 'started' && (crawl.progress || 0) === 0 ? 'indeterminate' : ''}"
                             style="width: ${crawl.progress || 0}%"></div>
                    </div>
                </div>
                ${!expanded ? '' : crawl.collapsed ? '<div class="idle-message">Loading crawl progress…</div>' : `
                ${warningHtml}
                ${setupHtml || snapshotsHtml || queuedSnapshotsNote ? `<div class="crawl-body">
                    <div class="snapshot-list">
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
            const expand = bucket && bucket !== expandedSnapshotBucket
                ? ` data-expand-progress-snapshots="${escapeAttr(bucket)}"` : '';
            const verb = expand || noun !== 'snapshot' ? 'Show' : 'View';
            const suffix = !expand && noun === 'snapshot' ? ' in Snapshots' : '';
            return `<div class="progress-overflow-note"><a href="${escapeAttr(item.url)}"${expand}>${verb} ${count.toLocaleString()} more ${escapeHtml(item.status)} ${noun}${count === 1 ? '' : 's'}${suffix}</a></div>`;
        }).join('');
    }

    function setOrchestratorState(state, label) {
        if (state === 'error') {
            monitor.classList.remove('empty');
            document.getElementById('metric-status').hidden = false;
        }
        const dot = document.getElementById('orchestrator-dot');
        dot.classList.remove('stopped', 'idle', 'running', 'error');
        dot.classList.add(state);
        document.getElementById('orchestrator-text').textContent = label;
        return dot;
    }

    const metricStrip = monitor.querySelector('.metric-strip');
    const nodeBadge = document.getElementById('metric-nodes');
    // The collapsed strip clips overflowing badges. Use the top layer so
    // tooltips stay visible even when the monitor docks at the bottom.
    function metricTooltip(id) {
        if (!HTMLElement.prototype.showPopover) return null;
        const tooltip = document.createElement('div');
        tooltip.id = id;
        tooltip.popover = 'manual';
        tooltip.setAttribute('role', 'tooltip');
        monitor.append(tooltip);
        return tooltip;
    }
    const nodeTooltip = metricTooltip('metric-nodes-tooltip');
    const textTooltip = metricTooltip('metric-tooltip');
    let tooltipBadge;
    function hideMetricTooltip() {
        if (!tooltipBadge) return;
        (tooltipBadge === nodeBadge ? nodeTooltip : textTooltip).hidePopover();
        tooltipBadge = null;
    }
    function showMetricTooltip(badge) {
        const tooltip = badge === nodeBadge ? nodeTooltip : textTooltip;
        if (!tooltip || tooltipBadge === badge) return;
        hideMetricTooltip();
        tooltipBadge = badge;
        if (tooltip === textTooltip) tooltip.textContent = badge.title;
        const rect = badge.getBoundingClientRect();
        tooltip.showPopover();
        const left = Math.min(rect.left, innerWidth - tooltip.offsetWidth - 8);
        const top = rect.bottom + 6 + tooltip.offsetHeight <= innerHeight
            ? rect.bottom + 6 : rect.top - tooltip.offsetHeight - 6;
        tooltip.style.left = Math.max(8, left) + 'px';
        tooltip.style.top = Math.max(8, top) + 'px';
    }
    nodeBadge.addEventListener('mouseenter', () => showMetricTooltip(nodeBadge));
    nodeBadge.addEventListener('mouseleave', hideMetricTooltip);
    nodeBadge.addEventListener('focus', () => showMetricTooltip(nodeBadge));
    nodeBadge.addEventListener('blur', hideMetricTooltip);
    document.addEventListener('keydown', event => { if (event.key === 'Escape') hideMetricTooltip(); });
    window.addEventListener('scroll', hideMetricTooltip, true);
    window.addEventListener('resize', hideMetricTooltip);

    // A tablet can switch between a mouse and touch. Remember the pointer
    // for browsers that deliver a tap's final click as a MouseEvent.
    let pointerType;
    document.addEventListener('pointerdown', event => {
        pointerType = event.pointerType;
        if (event.pointerType === 'touch' || !nodeBadge.contains(event.target)) hideMetricTooltip();
    });
    metricStrip.addEventListener('click', event => {
        const badge = event.target.closest('.metric-badge');
        if (!badge) return;
        if ((event.pointerType || pointerType) === 'touch') {
            // The node count and collection size share a border but have
            // independent tooltips. Include the padding around their icons.
            const metric = event.target.closest('#metric-nodes, #metric-size')
                || badge.querySelector(':scope > span[tabindex]:not([hidden])') || badge;
            showMetricTooltip(metric);
        } else if (collapseBtn.getClientRects().length) {
            hideMetricTooltip();
            toggleDetails();
        }
    });

    function renderNodes(nodes) {
        // Keep the badge accessible and provide a text fallback on browsers
        // without popovers. Only the table carries visual warning colors.
        // During a rolling upgrade a peer may still send a plain summary.
        if (!nodes.rows) {
            metricBadge('nodes', nodes.count, nodes.label, nodes.warning ? 'warning' : '');
            if (nodeTooltip) nodeTooltip.textContent = nodes.label;
            return;
        }
        const lines = [nodes.label];
        const rows = nodes.rows.map(row => {
            const ram = row.ram == null ? '—' : `${Math.round(row.ram)}%`;
            const cpu = row.load == null ? '—' : `${row.load.toFixed(1)} / ${row.cores}`;
            const disk = row.disk == null ? '—' : `${row.disk.toFixed(1)} GiB`;
            const warnings = Object.values(row.warnings);
            const status = row.status || warnings.join(', ') || 'healthy';
            lines.push(`${row.hostname} · ${status} · ${row.urls} URLs/hr · RAM ${ram} · CPU ${cpu} · ${disk} free`);
            const cell = (key, value) => `<td${row.warnings[key] ? ' class="error"' : ''}>${escapeHtml(value)}</td>`;
            return `<tr${warnings.length ? ' class="warning"' : ''}>
                <th scope="row">${escapeHtml(row.hostname)}</th>
                <td>${escapeHtml(row.urls)}</td>
                ${row.status ? `<td class="unavailable" colspan="3">${escapeHtml(row.status)}</td>`
                    : cell('ram', ram) + cell('cpu', cpu) + cell('disk', disk)}
            </tr>`;
        });
        metricBadge('nodes', nodes.count, lines.join('\n'), nodes.warning ? 'warning' : '');
        if (nodeTooltip) {
            nodeTooltip.innerHTML = `<table>
                <caption>${escapeHtml(nodes.label)}</caption>
                <thead><tr><th scope="col">Hostname</th><th scope="col">URLs/hr</th>
                    <th scope="col" aria-label="RAM pressure, percent">RAM %</th>
                    <th scope="col" aria-label="15-minute load / available cores">CPU</th>
                    <th scope="col">Local disk space free</th></tr></thead>
                <tbody>${rows.join('')}</tbody>
            </table>`;
        }
    }

    function metricBadge(name, text, tooltip, health = '', sampleTimes = []) {
        const el = document.getElementById(`metric-${name}`);
        if (!el) return;
        el.hidden = text == null;
        el.querySelector('.metric-text').textContent = text;
        if (el !== nodeBadge || !nodeTooltip) el.title = tooltip;
        el.setAttribute('aria-label', text == null ? tooltip : `${text}. ${tooltip}`);
        el.classList.toggle('warning', health === 'warning');
        el.classList.toggle('error', health === 'error');
        if (sampleTimes.some(Boolean)) el.dataset.sampleTimes = JSON.stringify(sampleTimes.filter(Boolean));
    }

    function updateSampleAge(event) {
        const badge = event.target.closest('[data-sample-times]');
        if (!badge) return;
        const times = JSON.parse(badge.dataset.sampleTimes);
        let index = 0;
        badge.title = badge.title.replace(/Sampled \d+ seconds ago/g, () => `Sampled ${Math.max(0, Math.round(serverNowMs() / 1000 - times[index++]))} seconds ago`);
        badge.setAttribute('aria-label', `${badge.querySelector('.metric-text').textContent}. ${badge.title}`);
    }
    monitor.addEventListener('pointerover', updateSampleAge);
    monitor.addEventListener('focusin', updateSampleAge);

    function updateMetrics(data) {
        const telemetry = document.getElementById('progress-telemetry');
        telemetry.hidden = !data.is_admin;
        const storage = document.getElementById('metric-storage');
        if (!data.is_admin) {
            storage.hidden = true;
            return;
        }
        const metrics = data.metrics;
        const age = ts => ts ? Math.max(0, Math.round(serverNowMs() / 1000 - ts)) : null;
        const stale = !metrics || age(metrics.sampled_at) > 180;
        const system = metrics?.system || {};
        const systemStale = !system.sampled_at || age(system.sampled_at) > 180;
        // Captures can stop or resume between minute-long throughput samples.
        const idle = data.snapshots_active === 0;
        const sample = [metrics?.sampled_at, system.sampled_at, data.collection?.sampled_at, stale, systemStale, idle].join(':');
        // Samples change about once a minute. Keep their DOM and formatting
        // between capture polls; refresh relative age when a badge is inspected.
        if (sample === renderedMetricsSample) return;
        renderedMetricsSample = sample;
        const shortNumber = value => Number(value.toFixed(1)).toLocaleString();
        const gb = value => value == null ? '—' : `${shortNumber(value / 1e9)} GB`;
        const sampled = ts => ts ? `Sampled ${age(ts)} seconds ago.` : '';
        const rate = metrics?.throughput;
        // Zero completions have no finite interval. Keep the rolling hour for
        // the tooltip and queue ETA even while the capture workers are idle.
        if (rate) {
            const hourly = idle ? 0 : rate.successful;
            const seconds = hourly ? 3600 / hourly : 0;
            const interval = `~${seconds >= 1 ? Math.round(seconds) : seconds < 0.1 ? '<0.1' : shortNumber(seconds)}s/URL`;
            const perHour = `${hourly} URLs/hr`;
            const showInterval = hourly > 0 && hourly <= 60;
            const alternate = showInterval ? perHour : interval;
            metricBadge('throughput', hourly ? (showInterval ? interval : perHour) : null,
                `${hourly ? alternate + ' · ' : ''}Last hour · ${rate.successful} URLs saved, ${rate.last_hour} attempts, ${rate.navigation_failures || 0} Chrome navigation failures. Last 30 minutes · ${rate.last_30_minutes} attempts. ${sampled(metrics.sampled_at)}`, '', [metrics.sampled_at]);
        } else {
            document.getElementById('metric-throughput').hidden = true;
        }
        // Share one badge but keep the node list and the size's sample age
        // independently accessible. Either reading can arrive first.
        const nodes = !stale && metrics?.nodes;
        const showNodes = nodes?.count > 1;
        const archiveBytes = data.collection?.bytes;
        const showSize = archiveBytes >= 1024 ** 3;
        storage.hidden = !showNodes && !showSize;
        if (showNodes) {
            renderNodes(nodes);
        } else {
            nodeBadge.hidden = true;
        }
        if (showSize) {
            const unit = Math.min(4, Math.floor(Math.log2(archiveBytes) / 10));
            const value = archiveBytes / 1024 ** unit;
            const size = `${unit < 3 ? Math.round(value) : shortNumber(value)} ${['B', 'KB', 'MB', 'GB', 'TB'][unit]}`;
            metricBadge('size', size, `Estimated collection size from recorded snapshot sizes visible to your account. ${sampled(data.collection.sampled_at)}`, '', [data.collection.sampled_at]);
        } else {
            document.getElementById('metric-size').hidden = true;
        }

        // Missing or expired counters say nothing about current resource health.
        const usedPercent = (free, total) => free != null && total > 0 ? 100 * (total - free) / total : 0;
        const pressure = percent => percent > 95 ? 'error' : percent > 90 ? 'warning' : '';
        const resource = (name, health, label, detail) => {
            if (systemStale || !health) {
                metricBadge(name, null, '', '', [system.sampled_at]);
                return;
            }
            metricBadge(name, label, `${detail} ${sampled(system.sampled_at)}`, health, [system.sampled_at]);
        };
        resource('cpu', pressure(system.cpu_percent), `CPU ${Math.round(system.cpu_percent)}%`,
            `1-minute ${system.usage_usec != null ? 'container CPU demand' : 'host load'} ${system.load_avg?.[0].toFixed(2)} / ${system.cpu_capacity} available cores.`);
        const host = usedPercent(system.memory_available_bytes, system.memory_total_bytes);
        const container = usedPercent(system.container_memory_available_bytes, system.container_memory_limit_bytes);
        const available = container > host ? system.container_memory_available_bytes : system.memory_available_bytes;
        resource('ram', pressure(Math.max(host, container)), `RAM ${gb(available)} free`,
            `Host RAM available · ${gb(system.memory_available_bytes)} of ${gb(system.memory_total_bytes)}.`
            + (system.container_memory_limit_bytes != null ? ` Container RAM available · ${gb(system.container_memory_available_bytes)} of ${gb(system.container_memory_limit_bytes)}.` : ''));
        const disk = usedPercent(system.disk_free_bytes, system.disk_total_bytes);
        resource('disk', pressure(disk), `${gb(system.disk_free_bytes)} free`,
            `Collection filesystem · ${shortNumber(disk)}% used of ${gb(system.disk_total_bytes)}.`);
        const io = !systemStale && system.io;
        // IOPS measures completed work. A quiet disk can have both low IOPS
        // and a single slow read. Only flag sustained, slow device activity.
        const slow = io?.mean_io_ms > 20 && io.busy_percent > 90;
        const iops = Math.round(io?.operations_per_second);
        const detail = io ? [
            slow && 'Slow I/O · more than 20 ms per operation and over 90% busy.',
            [io.device || 'Host total', `${shortNumber(io.bytes_per_second / 1e6)} MB/s`,
                io.mean_io_ms != null && `${io.mean_io_ms} ms per operation`,
                io.busy_percent != null && `${io.busy_percent}% busy`].filter(Boolean).join(' · '),
            [io.path, !io.device && io.mount_device, io.filesystem, io.mountpoint !== io.path && io.mountpoint && `mounted at ${io.mountpoint}`].filter(Boolean).join(' · '),
            io.archive && [io.archive.mountpoint, io.archive.device, io.archive.filesystem].filter(Boolean).join(' · '),
        ].filter(Boolean).join('\n') : '';
        metricBadge('iops', io?.busy_percent >= 90 && iops < 1000 ? `${iops} IOPS` : null, io ? `${detail}\n${sampled(system.sampled_at)}` : '',
            slow ? 'warning' : '', [system.sampled_at]);
        resource('io-delay', slow && 'warning', `I/O ${io?.mean_io_ms}ms`, detail);
    }

    // The tab controls also re-render the tree outside updateProgress.
    function hasActivity(data) {
        return data.active_crawls?.length || data.crawls_queued || data.crawls_active ||
            data.snapshots_queued || data.snapshots_active || data.archiveresults_queued || data.archiveresults_active;
    }

    const jobs = document.getElementById('archivebox-jobs');
    const jobTemplate = document.getElementById('archivebox-job');
    // Worker rows outlive an idle monitor. Forward taps to its visible
    // button so an idle tap can't change the saved preference for later.
    jobs?.addEventListener('click', () => {
        const toggle = monitor.querySelector('#progress-collapse');
        if (toggle.getClientRects().length) toggle.click();
    });

    let jobExpiry;
    function updateArchiveJobs(samples) {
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
            jobExpiry = setTimeout(() => updateArchiveJobs(active), (expires - now) * 1000 + 1);
        }
    }

    function updateProgress(data) {
        const serverMs = Date.parse(data.server_time || '');
        if (Number.isFinite(serverMs)) serverClockOffsetMs = serverMs - Date.now();
        if (data.is_admin) {
            updateArchiveJobs(data.archive_jobs);
            if (data.collection) document.dispatchEvent(new CustomEvent('archivebox:collection', {detail: data.collection}));
            latestMetrics = data.metrics || latestMetrics;
            latestCollection = data.collection || latestCollection;
            data.metrics = latestMetrics;
            data.collection = latestCollection;
        } else {
            latestMetrics = latestCollection = renderedMetricsSample = null;
        }
        updateMetrics(data);
        if (pollMode === 'summary' && data.is_admin) {
            // On a cold server the first request starts the shared sampler.
            // Pick up that first sample promptly, then use the slower cadence.
            if (firstSampleRetries > 0 && (!data.metrics || !data.collection)) {
                firstSampleRetries--;
                setPollingDelay(2000);
            } else {
                firstSampleRetries = 0;
                setPollingDelay(progressEndpoint.searchParams.has('snapshot_id') ? 2000 : 5000);
            }
        }
        idleMessage.style.color = '';

        if (data.active_crawls && detailsVisible()) {
            idleTicks = hasActivity(data) ? 0 : idleTicks + 1;
            setPollingDelay(idleTicks > 5 ? 10000 : 2000);
        }
        // A passive poll can have fresh runner status without a queue sample.
        const status = document.getElementById('metric-status');
        if (data.snapshots_queued == null) {
            setOrchestratorState(data.orchestrator_running ? 'idle' : 'stopped', data.orchestrator_running ? 'Runner online' : 'Waiting for activity');
            status.title = 'Runner status from the latest background check.';
            status.setAttribute('aria-label', status.textContent.trim());
            return;
        }

        // Reuse the existing progress counts; no additional polling or queries.
        const hasWorkers = data.total_workers > 0 || data.snapshots_active > 0;

        if (hasWorkers) {
            setOrchestratorState('running', 'Running');
        } else if (!data.orchestrator_running) {
            setOrchestratorState('stopped', 'Waiting for activity');
        } else {
            setOrchestratorState('idle', 'Idle');
        }

        const count = value => value == null ? '—' : Number(value).toLocaleString();
        const hourlyRate = data.metrics?.throughput?.last_hour;
        let queueEta = '';
        if (data.snapshots_queued > 0 && Number.isFinite(hourlyRate) && hourlyRate > 0
            && Date.now() / 1000 - data.metrics.sampled_at <= 180) {
            const minutes = Math.ceil(data.snapshots_queued * 60 / hourlyRate);
            const parts = [
                [Math.floor(minutes / 1440), 'd'],
                [Math.floor(minutes % 1440 / 60), 'hr'],
                [minutes % 60, 'min'],
            ].filter(([value]) => value > 0).map(([value, unit]) => `${value}${unit}`);
            queueEta = ` (~${parts.join(' ')})`;
        }
        status.hidden = !data.snapshots_queued && !data.snapshots_active;
        document.getElementById('orchestrator-text').textContent = data.snapshots_queued
            ? `${data.snapshots_active ? count(data.snapshots_active) + ' - ' : ''}${count(data.snapshots_queued)} queued${queueEta}`
            : data.snapshots_active ? `${count(data.snapshots_active)} active` : '';
        status.title = `${hasWorkers ? 'Running' : data.orchestrator_running ? 'Idle' : 'Waiting for activity'}. Snapshots: ${count(data.snapshots_active)} active, ${count(data.snapshots_queued)} queued. Crawl Jobs: ${count(data.crawls_active)} active, ${count(data.crawls_queued)} queued. Downloads: ${count(data.downloads_active)} active, ${count(data.downloads_queued)} queued.${data.orchestrator_pid ? ` Runner PID ${data.orchestrator_pid}.` : ''}`;
        if (data.total_workers == null) {
            status.title = `Snapshots: ${count(data.snapshots_active)} active, ${count(data.snapshots_queued)} queued. Expand for live worker counts.`;
        }
        status.setAttribute('aria-label', `${status.textContent.trim()}. ${status.title}`);
        metricBadge('indexing', data.indexing_active || data.indexing_queued ? `Indexing ${count(data.indexing_active)}${data.indexing_queued ? ` · ${count(data.indexing_queued)} queued` : ''}` : null,
            `Indexing: ${count(data.indexing_active)} active, ${count(data.indexing_queued)} queued.`);

        if (hideWhenIdle) {
            monitor.classList.toggle('empty', !hasActivity(data) && !metricStrip.querySelector('.metric-badge:not([hidden])'));
        }

        // Collapsed polls omit the tree (tree=0); keep the hidden DOM as-is.
        if (!data.active_crawls || !detailsVisible()) return;

        badgeIcons = new Map(Object.entries(data.badge_icons || {}));
        // Rank running hooks first on entry. Subsequent hook starts and
        // exits must not move a surviving card out from under the pointer.
        const positions = new Map((latestTree?.active_crawls || []).flatMap(c => c.active_snapshots)
            .map((row, index) => [row.id || row[0], index]));
        const rank = row => Array.isArray(row) ? Infinity : positions.get(row.id) ?? positions.size;
        // A different node may still be sampling, or have an older result.
        // Keep the latest count until a fresh sample (including zero) arrives.
        const prior = new Map(latestTree?.active_crawls.map(c => [c.id, c]));
        for (const crawl of data.active_crawls) {
            crawl.active_snapshots.sort((a, b) => rank(a) - rank(b));
            const last = prior.get(crawl.id);
            if (last?.totals_sampled_at > (crawl.totals_sampled_at ?? 0)) {
                for (const key of ['failed_snapshots', 'totals_sampled_at', 'first_snapshot_at', 'crawl_output_size',
                    'crawl_output_size_display', 'disk_bytes', 'disk_display', 'active_time', 'avg_snapshot_time', 'avg_snapshot_size', 'avg_snapshot_size_display']) {
                    if (last[key] !== undefined) crawl[key] = last[key];
                }
            }
        }
        latestTree = data;
        // Keep the icon even when the selected tab's crawl is collapsed.
        const visibleIds = new Set(data.active_crawls.flatMap(crawl => crawl.active_snapshots.map(snapshot => snapshot.id || snapshot[0])));
        for (const tab of data.screencasts || []) visibleIds.add(tab.id);
        for (const id of snapshotMedia.keys()) {
            if (!visibleIds.has(id)) snapshotMedia.delete(id);
        }
        if (expandedCrawl && !data.active_crawls.some(crawl => crawl.id === expandedCrawl)) expandedCrawl = 'auto';
        updateScreencastPanel(data);
        renderTree(data);
    }

    function renderTree(data) {
        if (data.active_crawls.length > 0) {
            idleMessage.style.display = 'none';
            const hidden = data.hidden_crawls || [];
            // Replace the selected preview with its details in place, even
            // when all three regular slots are occupied by running crawls.
            const previews = new Map((data.queued_crawls || []).map(c => [c.id, {...c, status: 'queued', collapsed: true}]));
            const cards = [];
            for (const crawl of data.active_crawls) {
                if (previews.has(crawl.id)) previews.set(crawl.id, crawl);
                else cards.push(crawl);
            }
            // Tabular digits let all rows reserve the widest counters without
            // measuring the DOM on each poll or padding small jobs for 5-digit totals.
            let doneChars = 0;
            let failedChars = 0;
            for (const crawl of cards) {
                if (crawl.status !== 'started') continue;
                const total = Math.max(crawl.total_snapshots || 0, crawl.urls_count || 0);
                doneChars = Math.max(doneChars, `${crawl.completed_snapshots || 0}/${total}`.length);
                if (crawl.failed_snapshots) failedChars = Math.max(failedChars, String(crawl.failed_snapshots).length);
            }
            crawlTree.style.setProperty('--done-width', `${doneChars}ch`);
            crawlTree.style.setProperty('--failed-width', failedChars ? `calc(${failedChars}ch + 28px)` : '0px');
            const queue = Array.from(previews.values(), crawl => renderCrawl(crawl));
            const more = hidden.filter(item => item.status === 'queued');
            // Some newest jobs already appear in cards. The five oldest
            // always end the queue, regardless of how many crawls are running.
            if (more.length) queue.splice(-5, 0, renderOverflowNotes(more, 'crawl'));
            const overflow = renderOverflowNotes(hidden.filter(item => item.status !== 'queued'), 'crawl');
            const byCrawl = new Map();
            const active = new Map((data.screencasts || []).filter(tab => tab.active).map(tab => [tab.id, tab.crawl_id]));
            for (const button of tabs.querySelectorAll('.tab')) {
                const id = active.get(button.dataset.targetId);
                if (!id) continue;
                if (!byCrawl.has(id)) byCrawl.set(id, []);
                byCrawl.get(id).push(button);
            }
            replaceCrawlTree(cards.map(c => renderCrawl(c, byCrawl.get(c.id))).join('') + overflow + queue.join(''));
            if (focusSnapshot) {
                const toggle = crawlTree.querySelector(`[data-snapshot-id="${focusSnapshot}"] .snapshot-toggle`);
                if (toggle) {
                    toggle.focus({preventScroll: true});
                    const row = toggle.closest('.snapshot-item');
                    treeContainer.scrollTop += row.getBoundingClientRect().top - treeContainer.getBoundingClientRect().top;
                    focusSnapshot = '';
                }
            }
        } else if (hasActivity(data)) {
            idleMessage.style.display = 'none';
            replaceCrawlTree(`
                <div class="idle-message">
                    ${data.snapshots_active || 0} snapshots processing, ${data.archiveresults_active || 0} extractors running
                </div>
            `);
        } else {
            idleMessage.style.display = '';
            // Build the URL for recent crawls (last 24 hours)
            var yesterday = new Date(Date.now() - 24*60*60*1000).toISOString().split('T')[0];
            var recentUrl = '/admin/crawls/crawl/?created_at__gte=' + yesterday + '&o=-1';
            idleMessage.innerHTML = `No active crawls (${data.crawls_queued || 0} pending, ${data.crawls_active || 0} started, <a href="${recentUrl}" style="color: light-dark(#175fa6, var(--blue));">${data.crawls_recent || 0} recent</a>)`;
            replaceCrawlTree('');
        }

        paintLivePreview(viewport.querySelector('img'));
        pruneHookState();
        updateDurationBadges();
    }

    const progressEndpoint = new URL(monitor.dataset.progressEndpoint || '/progress.json', window.location.href);
    progressEndpoint.searchParams.set('poll', '1');
    const detailPanel = monitor.querySelector('.progress-content');
    let onScreen = false;
    let detailOnScreen = false;
    let pollMode;
    let frameOnScreen = false;
    let awayTimer = null;
    let backgroundPolling = false;
    let summaryViewportPause = false;
    let firstSampleRetries = 2;
    function detailsVisible() {
        return onScreen && detailOnScreen && !isCollapsed && !document.hidden;
    }
    let progressRequestInFlight = false;
    let slowSince = null;
    let actionPendingRefresh = false;
    let expandedSnapshotBucket = '';
    let expansionFocus = null;

    function fetchProgress() {
        // Opening a replay replaces the queued snapshot's progress panel.
        // Its interval and already-running fetch must stop using that old DOM.
        if (!monitor.isConnected) {
            stopPolling();
            return;
        }
        // Slow responses must not let the one-second timer queue more work
        // against the same endpoint. Release after errors too so polling recovers.
        if (progressRequestInFlight || (pollMode === 'away' && !backgroundPolling)) return;
        progressRequestInFlight = true;
        const requestStarted = performance.now();
        let httpStatus = null;
        // Bypass the browser cache before transmission: identical live polls in
        // other tabs can otherwise wait on its entry lock despite no-store responses.
        const omittedTree = !detailsVisible();
        const requestedBucket = expandedSnapshotBucket;
        const requestedCrawl = expandedCrawl;
        const selectionChanged = () => requestedBucket !== expandedSnapshotBucket || requestedCrawl !== expandedCrawl;
        const requestUrl = new URL(progressEndpoint);
        // After a successful PATCH, bypass any node's pre-action tree.
        if (actionPendingRefresh) {
            requestUrl.searchParams.set('poll', '0');
            actionPendingRefresh = false;
        }
        const sampledAt = Math.min(latestMetrics?.sampled_at || 0, latestCollection?.sampled_at || 0);
        if (!sampledAt || serverNowMs() / 1000 - sampledAt >= 60) requestUrl.searchParams.set('metrics', '1');
        const rows = !backgroundPolling && window.archiveboxLibraryLayout?.liveRows();
        if (rows?.length) requestUrl.searchParams.set('rows', rows);
        if (backgroundPolling) requestUrl.searchParams.set('background', '1');
        if (omittedTree) requestUrl.searchParams.set('tree', '0');
        else {
            if (useScreenshots()) requestUrl.searchParams.set('screenshots', '1');
            requestUrl.searchParams.set('expanded_crawl', requestedCrawl);
            if (pinnedTab && pinnedTab === expandedSnapshot) requestUrl.searchParams.set('focus_snapshot', pinnedTab);
            if (requestedBucket) requestUrl.searchParams.set('more_snapshots', requestedBucket);
        }
        fetch(requestUrl, { credentials: 'same-origin', cache: 'no-store' })
            .then(response => {
                httpStatus = response.status;
                if (!response.ok) throw new Error(`HTTP ${response.status}`);
                return response.json();
            })
            .then(data => {
                if (!monitor.isConnected) {
                    stopPolling();
                    return;
                }
                const now = performance.now();
                const responseMs = now - requestStarted;
                // Count consecutive slow responses, never time spent away from
                // the monitor or a single request that took ten seconds.
                if (data.error || pollMode === 'away' || responseMs <= 500) slowSince = null;
                else slowSince ??= now;
                const slow = slowSince != null && now - slowSince >= 10000;
                // Use the server that answered this poll. Load balancing can
                // change it while the minute-long system sample stays cached.
                const hostname = slow && data.server_hostname;
                const latency = `${Math.round(responseMs)}ms`;
                metricBadge('web', data.error ? 'Web error' : slow ? latency : null,
                    `Last progress request${hostname ? ' · ' + hostname : ''} · HTTP ${httpStatus} · ${Math.round(responseMs)} ms including network and JSON transfer.`,
                    data.error ? 'error' : slow ? 'warning' : '');
                if (hostname) {
                    const host = document.createElement('span');
                    host.className = 'metric-hostname';
                    host.textContent = hostname;
                    document.querySelector('#metric-web .metric-text').append(' - ', host);
                }
                if (data.error) {
                    console.error('Progress API error:', data.error, data.traceback);
                    setOrchestratorState('error', 'Backend not responding');
                    idleMessage.textContent = 'API Error: ' + data.error;
                    idleMessage.style.color = 'light-dark(#b4232a, #ff9996)';
                    return;
                }
                if (data.rows) {
                    window.archiveboxLibraryLayout.updateRows(data.rows);
                    updateRateLimitBadges();
                }
                monitor.classList.toggle('is-guest', data.is_admin === false);
                // An empty live snapshot has no cards to update. Load its final
                // server-rendered results once, without interrupting opened files.
                const emptySnapshot = document.getElementById('snapshot-empty-state');
                // A background heartbeat may see completion too. Wait for the
                // first visible poll before navigating and loading replay outputs.
                if (pollMode !== 'away' && !document.hidden && emptySnapshot && ['queued', 'started', 'paused'].includes(emptySnapshot.dataset.snapshotState)
                    && data.scope?.snapshot_status === 'sealed'
                    && data.scope.snapshot_id.replace(/-/g, '') === progressEndpoint.searchParams.get('snapshot_id')?.replace(/-/g, '')) {
                    stopPolling();
                    window.location.reload();
                    return;
                }
                if (actionPendingRefresh || (!omittedTree && selectionChanged())) return;
                const restoreExpansionFocus = expansionFocus && document.activeElement === expansionFocus.link;
                updateProgress(data);
                if (rows?.length && performance.now() < 4500) setPollingDelay(1000);
                if (expansionFocus?.bucket === requestedBucket && !omittedTree) {
                    if (restoreExpansionFocus && !expansionFocus.link.isConnected) {
                        const crawl = [...crawlTree.querySelectorAll('.crawl-item')].find(item => item.dataset.crawlId.replaceAll('-', '') === requestedBucket.split(':')[0]);
                        const row = [...crawl?.querySelectorAll('.snapshot-item[data-snapshot-id]') || []]
                            .find(item => !expansionFocus.visible.has(item.dataset.snapshotId));
                        row?.querySelector('a')?.focus({ preventScroll: true });
                    }
                    expansionFocus = null;
                }
            })
            .catch(error => {
                if (!monitor.isConnected) {
                    stopPolling();
                    return;
                }
                console.error('Progress fetch error:', error);
                slowSince = null;
                metricBadge('web', httpStatus ? `Web HTTP ${httpStatus}` : 'Web unavailable', `Last progress request failed after ${Math.round(performance.now() - requestStarted)} ms. ${new Date().toLocaleTimeString()}.`, 'error');
                setOrchestratorState('error', 'Backend not responding');
                idleMessage.textContent = 'Fetch Error: ' + error.message;
                idleMessage.style.color = 'light-dark(#b4232a, #ff9996)';
            })
            .finally(() => {
                progressRequestInFlight = false;
                // Expanded while a tree-less poll was in flight: load the tree now.
                if (actionPendingRefresh || (detailsVisible() && pollInterval && (omittedTree || selectionChanged()))) fetchProgress();
            });
    }

    // CDP frames arrive faster than the JSON poll. Refresh the visible frame
    // on its own cheap timer (one local file read per request), never while
    // collapsed, hidden, or still waiting on the previous frame.
    const screencastFrameMs = 1000;
    const screencastFrameInterval = setInterval(() => {
        if (!monitor.isConnected) {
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

    function startPolling() {
        if (pollInterval || !monitor.isConnected) return;
        fetchProgress();
        pollInterval = setInterval(fetchProgress, pollDelayMs);
    }

    function stopPolling() {
        if (pollInterval) {
            clearInterval(pollInterval);
            pollInterval = null;
        }
    }

    function setPollingDelay(ms) {
        if (pollDelayMs === ms) return;
        pollDelayMs = ms;
        if (pollInterval) {
            clearInterval(pollInterval);
            pollInterval = setInterval(fetchProgress, pollDelayMs);
        }
    }

    const metricBadges = metricStrip.querySelectorAll('.metric-badge');
    function fitMetricBadges() {
        if (!isCollapsed) return;
        // Keep overflow badges in layout so a shorter live value or a wider
        // viewport can reveal them again. Visibility also removes their tab stops.
        const strip = metricStrip.getBoundingClientRect();
        const overflow = Array.from(metricBadges, badge => {
            const box = badge.getBoundingClientRect();
            return box.right > strip.right || box.left < strip.left;
        });
        metricBadges.forEach((badge, index) => badge.classList.toggle('overflows-strip', overflow[index]));
    }
    const badgeObserver = new ResizeObserver(entries => {
        // Live polling can remove the tapped badge while its tooltip is open.
        if (tooltipBadge && !tooltipBadge.getClientRects().length) hideMetricTooltip();
        // Keep the last form controls above the mobile dock when alerts wrap.
        // The border box already includes the device's safe area.
        const dock = entries.find(entry => entry.target === monitor);
        if (dock && isCollapsed && monitor.parentElement?.id === 'container') {
            monitor.parentElement.style.setProperty('--progress-dock-height', `${dock.borderBoxSize[0].blockSize}px`);
        }
        fitMetricBadges();
    });
    badgeObserver.observe(monitor, {box: 'border-box'});
    badgeObserver.observe(metricStrip);
    metricBadges.forEach(badge => badgeObserver.observe(badge));

    function setCollapsedState(collapsed) {
        isCollapsed = collapsed;
        if (isCollapsed) {
            monitor.classList.add('collapsed');
            collapseBtn.textContent = 'Details';
            collapseBtn.setAttribute('aria-expanded', 'false');
            fitMetricBadges();
        } else {
            monitor.classList.remove('collapsed');
            collapseBtn.textContent = 'Hide';
            collapseBtn.setAttribute('aria-expanded', 'true');
        }
        visibilityChanged();
    }

    function setActionButtonState(btn, busy) {
        if (!btn) return;
        const label = btn.dataset.label || '✕';
        btn.disabled = !!busy;
        btn.classList.toggle('is-busy', !!busy);
        btn.textContent = busy ? '…' : label;
    }

    function patchProgressItem(url, action, btn, errorLabel) {
        // Snapshot detail embeds this monitor read-only. Its login hint can
        // show links to Django admin, never authorize a PATCH from the viewer.
        if (monitor.dataset.progressScope === 'snapshot') return Promise.resolve();
        if (!url || !action) return;
        setActionButtonState(btn, true);

        return fetch(url, {
            method: 'PATCH',
            headers: buildApiHeaders(),
            credentials: 'same-origin',
            body: JSON.stringify({ action: action }),
        })
        .then(response => response.json().then(data => ({response, data})))
        .then(({response, data}) => {
            if (!response.ok) throw new Error(data.detail || data.error || `HTTP ${response.status}`);
            if (data.error) throw new Error(data.error);
            actionPendingRefresh = true;
            fetchProgress();
        })
        .catch(error => {
            console.error(`${errorLabel} failed:`, error);
            setActionButtonState(btn, false);
        });
    }

    function toggleDetails() {
        rememberCollapsed(!isCollapsed);
        setCollapsedState(!isCollapsed);
    }
    collapseBtn.addEventListener('click', toggleDetails);
    // A click before the deferred script ran used to leave the panel collapsed.
    collapseBtn.disabled = false;
    monitor.addEventListener('click', function(event) {
        // Only blank surfaces toggle here. Badges handle touch separately and the
        // crawl tree, preview and action buttons handle their own interactions.
        if (event.target.matches('.progress-content, .tree-container, #crawl-tree, .idle-message, #progress-monitor')
            && collapseBtn.getClientRects().length) toggleDetails();
    });

    crawlTree.addEventListener('click', function(event) {
        const tab = event.target.closest('.crawl-tabs .tab');
        if (tab) {
            const id = tab.parentNode.dataset.targetId;
            expandedSnapshot = focusSnapshot = id;
            selectCrawl(tab.closest('.crawl-item').dataset.crawlId, id, true);
            return;
        }
        const plainClick = event.button === 0 && !event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey;
        const snapshotToggle = event.target.closest('.snapshot-toggle');
        const snapshotLink = plainClick && event.target.closest('.snapshot-header-link');
        if (snapshotToggle || snapshotLink) {
            const id = event.target.closest('.snapshot-item').dataset.snapshotId;
            const hasTab = latestTree.screencasts?.some(item => item.id === id);
            if (snapshotLink && !hasTab) return;
            event.preventDefault();
            if (snapshotToggle) expandedSnapshot = expandedSnapshot === id ? '' : id;
            if (hasTab) selectCrawl(event.target.closest('.crawl-item').dataset.crawlId, id, true);
            else renderTree(latestTree);
            snapshotToggle?.focus({preventScroll: true});
            return;
        }
        const header = event.target.closest('.crawl-header');
        const settings = event.target.closest('.crawl-settings');
        if (settings) {
            // Keep the disclosure open across progress polls for this crawl only.
            const id = header.closest('.crawl-item').dataset.crawlId;
            settingsCrawl = settingsCrawl === id ? '' : id;
            settings.setAttribute('aria-expanded', String(settingsCrawl === id));
            return;
        }
        const title = plainClick && event.target.closest('.crawl-title-link');
        if (header && (title || !event.target.closest('a, button:not(.crawl-toggle)'))) {
            const id = header.closest('.crawl-item').dataset.crawlId;
            const opening = title || header.querySelector('.crawl-toggle').getAttribute('aria-expanded') === 'false';
            // Prefer a live tab over a saved screenshot, even if all tabs
            // for this crawl have been hidden in the browser.
            const matches = latestTree.screencasts?.filter(item => item.crawl_id === id) || [];
            if (title && !matches.length) return;
            event.preventDefault();
            const live = matches.find(item => item.active && item.id === selectedTab?.id)
                || matches.find(item => item.active) || matches[0];
            selectCrawl(opening ? id : '', opening ? live?.id : undefined, true);
            return;
        }
        const expansion = event.target.closest('a[data-expand-progress-snapshots]');
        if (expansion && plainClick) {
            event.preventDefault();
            expandedSnapshotBucket = expansion.dataset.expandProgressSnapshots;
            expansionFocus = {
                link: expansion, bucket: expandedSnapshotBucket,
                visible: new Set(Array.from(expansion.closest('.crawl-item').querySelectorAll('.snapshot-item[data-snapshot-id]'), item => item.dataset.snapshotId)),
            };
            fetchProgress();
            return;
        }
        const actionBtn = event.target.closest('.crawl-action-btn');
        if (actionBtn) {
            event.preventDefault();
            event.stopPropagation();
            patchProgressItem(
                actionBtn.dataset.crawlId ? `/api/v1/crawls/crawl/${actionBtn.dataset.crawlId}` : '',
                actionBtn.dataset.crawlAction,
                actionBtn,
                'Crawl action',
            );
            return;
        }
        const btn = event.target.closest('.cancel-item-btn');
        if (!btn) return;
        event.preventDefault();
        event.stopPropagation();

        const cancelType = btn.dataset.cancelType;
        if (cancelType === 'crawl') {
            patchProgressItem(btn.dataset.crawlId ? `/api/v1/crawls/crawl/${btn.dataset.crawlId}` : '', 'cancel', btn, 'Cancel crawl');
        } else if (cancelType === 'snapshot') {
            patchProgressItem(btn.dataset.snapshotId ? `/api/v1/core/snapshot/${btn.dataset.snapshotId}` : '', 'cancel', btn, 'Cancel snapshot');
        }
    });

    // The template restores the saved geometry before paint. The initial
    // ResizeObserver notification measures all badges after layout.
    visibilityChanged();

    function resumeVisiblePolling() {
        const keepSummaryCadence = summaryViewportPause && pollMode === 'summary' && pollInterval !== null;
        clearTimeout(awayTimer);
        awayTimer = null;
        summaryViewportPause = false;
        backgroundPolling = false;
        if (keepSummaryCadence) return;
        idleTicks = 0;
        stopPolling();
        // A replay waiting on its snapshot needs prompt completion updates even
        // with details closed. Its status is one authorized primary-key lookup.
        pollDelayMs = detailsVisible() || progressEndpoint.searchParams.has('snapshot_id') ? 2000 : 5000;
        startPolling();
    }

    function visibilityChanged() {
        // A visible snapshot header must still see its own completion when
        // the expanded details are outside the viewport.
        const snapshotPoll = progressEndpoint.searchParams.has('snapshot_id');
        const summary = isCollapsed || snapshotPoll || monitor.classList.contains('empty');
        const mode = detailsVisible() ? 'detail' : onScreen && summary && !document.hidden ? 'summary' : 'away';
        if (mode === pollMode) {
            if (document.hidden && summaryViewportPause) {
                summaryViewportPause = false;
                stopPolling();
            }
            return;
        }
        const previousMode = pollMode;
        pollMode = mode;
        if (mode === 'away') slowSince = null;
        if (mode !== 'away') {
            resumeVisiblePolling();
        } else if (!awayTimer && !backgroundPolling) {
            const scoped = progressEndpoint.searchParams.has('snapshot_id') || progressEndpoint.searchParams.has('crawl_id');
            // Form focus can briefly move the compact header out of view. Keep
            // its next poll due as scheduled instead of competing with the form.
            summaryViewportPause = previousMode === 'summary' && !scoped && !document.hidden && pollInterval !== null;
            if (!summaryViewportPause) stopPolling();
            awayTimer = setTimeout(() => {
                awayTimer = null;
                summaryViewportPause = false;
                stopPolling();
                backgroundPolling = true;
                pollDelayMs = 30000;
                startPolling();
            }, 5000);
        }
    }

    const viewportObserver = new IntersectionObserver(entries => {
        for (const entry of entries) {
            const visible = entry.isIntersecting && entry.intersectionRect.width > 0 && entry.intersectionRect.height > 0;
            if (entry.target === screencastPanel) frameOnScreen = visible;
            else if (entry.target === detailPanel) detailOnScreen = visible;
            // The idle strip has zero height. Its position still tells us
            // whether to poll for new work or back off while scrolled away.
            else onScreen = entry.isIntersecting && entry.intersectionRect.width > 0;
        }
        visibilityChanged();
        if (frameOnScreen && selectedTab && !placeholder.hidden) loadScreencastFrame();
    }, { threshold: [0, 0.001] });
    viewportObserver.observe(monitor);
    viewportObserver.observe(detailPanel);
    viewportObserver.observe(screencastPanel);
    document.addEventListener('visibilitychange', visibilityChanged);
    updateRateLimitBadges();
    const durationInterval = setInterval(() => {
        if (!monitor.isConnected) {
            badgeObserver.disconnect();
            viewportObserver.disconnect();
            document.removeEventListener('visibilitychange', visibilityChanged);
            clearTimeout(awayTimer);
            stopPolling();
            clearInterval(durationInterval);
            return;
        }
        updateRateLimitBadges();
        if (detailsVisible()) updateDurationBadges();
    }, 1000);
})();
