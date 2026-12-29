(() => {
    const form = document.getElementById('add-form');
    if (!form) return;

    {
        const tip = document.querySelector('.crawl-explanation');
        const key = 'archivebox.add.crawl-tip-clicks';
        const dismissAfter = 3;
        let clicks = 0;
        function readClicks() {
            try {
                return Number(localStorage.getItem(key)) || 0;
            } catch (_) {
                return 0;
            }
        }
        clicks = readClicks();
        tip.hidden = clicks >= dismissAfter;
        tip.addEventListener('click', (event) => {
            // Keep links and the selectable example URL fully interactive.
            if (event.target.closest('a, .crawl-tip-url')) return;
            // The explicit close control uses the existing persisted dismissal
            // count, including browsers that already dismissed the old tip.
            clicks = event.target.closest('.crawl-tip-dismiss') ? dismissAfter : Math.max(clicks, readClicks()) + 1;
            try {
                localStorage.setItem(key, String(clicks));
            } catch (_) {
                // Storage may be disabled; still dismiss for this visit.
            }
            tip.hidden = clicks >= dismissAfter;
        });
    }

    // Triple-click the example URL in the tip to select just the URL (not the surrounding text)
    document.querySelectorAll('.crawl-tip-url').forEach((el) => {
        el.addEventListener('mousedown', (e) => {
            if (e.detail >= 3) {
                e.preventDefault();
                const range = document.createRange();
                range.selectNodeContents(el);
                const sel = window.getSelection();
                sel.removeAllRanges();
                sel.addRange(range);
            }
        });
    });

    // URL preview / counter
    const urlTextarea = document.querySelector('textarea[name="url"]');
    // Keep the full examples available in Help even after the user starts typing.
    urlTextarea.placeholder = 'Paste URLs or text containing links…';
    const urlCounter = document.getElementById('url-counter');
    const urlHighlightLayer = document.getElementById('url-highlight-layer');
    const detectedURLsPanel = form.querySelector('.detected-urls-panel');
    const detectedURLsSummary = document.getElementById('detected-urls-summary');
    const detectedURLsList = document.getElementById('detected-urls-list');
    const maxURLsInput = document.querySelector('input[name="max_urls"]');
    const sharedURLPattern = urlTextarea.dataset.urlRegex || '(?=(http[s]?://(?:[a-zA-Z]|[0-9]|[-_$@.&+!*\\(\\),]|[^\\u0000-\\u007F])+[^\\]\\[<>"\\\'\\s]+))';
    const previewURLPattern = (
        sharedURLPattern && sharedURLPattern.startsWith('(?=(') && sharedURLPattern.endsWith('))')
    ) ? sharedURLPattern.slice(4, -2) : sharedURLPattern;
    const urlMatchRegex = previewURLPattern ? new RegExp(`^${previewURLPattern}`, 'i') : null;
    const fallbackURLMatchRegex = /^https?:\/\/[^\s<>"']+/i;
    const urlValidationRegex = previewURLPattern ? new RegExp(`^${previewURLPattern}$`, 'i') : fallbackURLMatchRegex;
    const urlPalette = [
        { bg: 'rgba(0, 115, 230, 0.16)', border: 'rgba(0, 115, 230, 0.5)' },
        { bg: 'rgba(214, 90, 49, 0.18)', border: 'rgba(214, 90, 49, 0.55)' },
        { bg: 'rgba(5, 132, 95, 0.17)', border: 'rgba(5, 132, 95, 0.52)' },
        { bg: 'rgba(142, 68, 173, 0.17)', border: 'rgba(142, 68, 173, 0.52)' },
        { bg: 'rgba(191, 90, 242, 0.16)', border: 'rgba(191, 90, 242, 0.5)' },
        { bg: 'rgba(210, 105, 30, 0.16)', border: 'rgba(210, 105, 30, 0.5)' },
    ];
    const requiredSearchPlugin = form.dataset.requiredSearchPlugin || '';
    const sameDomainToggleSlot = document.getElementById('same-domain-toggle-slot');
    sameDomainToggleSlot.append(...form.querySelectorAll('.url-filters-toggle'));
    sameDomainToggleSlot.prepend(form.elements.url_filters_only_new.closest('label'));
    // Move the existing inputs, keeping their listeners, draft text and the
    // single named textarea that the preview and the server both read.
    const filterGrid = form.querySelector('.url-filters-grid');
    const editorTemplate = document.getElementById('url-filter-editor');
    const ruleSummaries = {};
    const filterHelp = filterGrid.parentElement.querySelector('.help-text');
    filterHelp.textContent = 'If a URL matches both lists, it’s excluded.';
    for (const column of filterGrid.querySelectorAll('.url-filters-column')) {
        const editor = editorTemplate.content.firstElementChild.cloneNode(true);
        const title = column.querySelector('.url-filter-label').textContent.trim();
        const widget = column.querySelector('.config-url-rules');
        const raw = widget.querySelector('.config-rule-raw');
        editor.querySelector('.url-filter-label').textContent = title;
        ruleSummaries[raw.name] = editor.querySelector('.rule-summary');
        widget.querySelector('[role="tablist"]').setAttribute('aria-label', title);
        widget.querySelector('[data-rule-regex]').setAttribute('aria-label', title + ' regex rules');
        column.querySelector('.url-filter-label-row').remove();
        editor.append(...column.children);
        column.replaceWith(editor);
        if (raw.name === 'url_filters_denylist') editor.querySelector('summary').append(filterHelp);
        const invalid = form.querySelector('.url-filters-field .error')?.textContent.includes(raw.dataset.configKey);
        editor.open = Boolean(invalid);
        widget.toggleAttribute('data-invalid', Boolean(invalid));
        if (!editorTemplate.hasAttribute('data-can-compose')) {
            widget.querySelector('.config-rule-presets').hidden = true;
            widget.querySelector('.config-rule-defaults').hidden = true;
        }
    }

    const savePages = document.getElementById('save-pages');
    const importURLs = document.getElementById('import-urls');
    const importOptions = document.getElementById('import-options');
    const crawlFields = document.getElementById('crawl-fields');
    const depthChoices = document.getElementById('id_depth');
    const moreDepths = document.getElementById('more-depths');
    const wholeDomain = document.getElementById('whole-domain');
    const depthHelp = document.getElementById('depth-help');
    const moreOptions = document.getElementById('more-options');
    const crawlLimits = document.getElementById('crawl-limits');

    // The Import chooser shares a draft with Save. Switching tabs never
    // changes the submitted depth, even when a bulk action prefilled it.
    function showImport(open) {
        importOptions.hidden = !open;
        crawlFields.hidden = open;
        savePages.setAttribute('aria-pressed', String(!open));
        importURLs.setAttribute('aria-pressed', String(open));
    }
    importURLs.addEventListener('click', () => showImport(true));
    savePages.addEventListener('click', () => showImport(false));
    document.getElementById('crawl-follow-links').addEventListener('click', () => {
        showImport(false);
        if (wholeDomain.ariaPressed === 'true') {
            crawlLimits.open = true;
            wholeDomain.focus();
            return;
        }
        const current = Number(form.elements.depth.value) || 1;
        depthChoices.querySelector('input[value="' + current + '"]').click();
        depthChoices.querySelector('input:checked').focus();
    });

    function showMoreDepths() {
        moreDepths.hidden = true;
        moreDepths.setAttribute('aria-expanded', 'true');
        for (const label of depthChoices.querySelectorAll('label[hidden]')) label.hidden = false;
    }
    moreDepths.addEventListener('click', event => {
        showMoreDepths();
        // Keyboard focus would otherwise be lost when the button disappears.
        if (event.detail === 0) depthChoices.querySelector('input[value="3"]').focus();
    });
    wholeDomain.addEventListener('click', () => {
        // Keep the entered pages, even deep links. Add each site's sitemap
        // only once, including when the user already pasted it.
        const urls = new Set();
        const sitemaps = new Set();
        for (const {url} of extractURLs(urlTextarea.value)) {
            if (!URL.canParse(url)) continue;
            const parsed = new URL(url);
            urls.add(parsed.href);
            sitemaps.add(parsed.origin + '/sitemap.xml');
        }
        if (!sitemaps.size) {
            urlTextarea.focus();
            return;
        }
        const missing = [...sitemaps].filter(url => !urls.has(url));
        if (missing.length) urlTextarea.value += (urlTextarea.value.endsWith('\n') ? '' : '\n') + missing.join('\n');
        // Use the existing filter widget to generate the host allowlist
        // from the final URL list and keep the preview and saved rules in sync.
        const fields = form.elements;
        // Preserve manually entered inclusion rules instead of replacing them.
        if (!fields.url_filters_allowlist.value.trim() || fields.url_filters_subpaths_only.checked) {
            fields.url_filters_subpaths_only.checked = false;
            fields.url_filters_same_domain_only.checked = true;
        }
        dispatchChange(urlTextarea);
        // The radio submits depth=4. Mark the preset after the radio events
        // so choosing +4 directly can still move the highlight back to it.
        depthChoices.querySelector('input[value="4"]').click();
        wholeDomain.ariaPressed = 'true';
    });

    function showDepthFilters(event) {
        const depth = Number(form.elements.depth.value);
        wholeDomain.ariaPressed = 'false';
        depthHelp.hidden = depth < 2;
        depthHelp.querySelector('span').textContent = depth;
        // Whole domain and restored drafts can select a deeper hop directly.
        if (depth > 2) showMoreDepths();
        // Collapse only on a depth selection. On load, a validation error
        // or a link to a specific limit may have opened the section.
        if (event || depth > 0) crawlLimits.open = depth > 0;
    }
    depthChoices.addEventListener('change', showDepthFilters);
    depthChoices.addEventListener('click', showDepthFilters);
    form.addEventListener('reset', () => queueMicrotask(showDepthFilters));

    const personaConfigData = JSON.parse(document.getElementById('add-persona-config').textContent);
    const personaSelect = document.querySelector('select[name="persona"]');
    const personaStatus = document.getElementById('add-persona-status');
    const submitButton = form.querySelector('#submit');
    const affinity = form.elements.namedItem('crawl_affinity');
    if (affinity) {
        const section = affinity.closest('#crawl-affinity');
        const preview = section.querySelector('.help-text');
        const limits = section.closest('details');
        let timer, request;
        function updateMatches() {
            clearTimeout(timer);
            request?.abort();
            preview.textContent = '';
            if (!limits.open) return;
            const {signal} = request = new AbortController();
            timer = setTimeout(async () => {
                try {
                    const response = await fetch('?' + new URLSearchParams({preview_affinity: affinity.value}), {signal});
                    const {matches, error} = await response.json();
                    if (signal.aborted) return;
                    preview.textContent = error || (matches.length
                        ? 'Matching runners · ' + matches.slice(0, 4).join('  •  ') + (matches.length > 4 ? '  +' + (matches.length - 4) : '')
                        : 'No matching runners online. The crawl will wait.');
                } catch {
                    if (!signal.aborted) preview.textContent = 'Machine preview unavailable.';
                }
            }, 200);
        }
        limits.addEventListener('toggle', updateMatches);
        section.addEventListener('input', updateMatches);
        affinity.addEventListener('archivebox:load', updateMatches);
        updateMatches();
    }
    const personaFieldKeys = {
        crawl_affinity: 'CRAWL_AFFINITY',
        crawl_max_concurrent_snapshots: 'CRAWL_MAX_CONCURRENT_SNAPSHOTS',
        delete_after: 'DELETE_AFTER',
        timeout: 'TIMEOUT',
        permissions: 'PERMISSIONS',
        url_filters_only_new: 'ONLY_NEW',
    };
    const initialPersona = personaSelect?.value || '';
    form.dataset.defaultDenylist = embeddedPersona(initialPersona)?.effective_config.DEFAULT_URL_DENYLIST ?? '';
    let appliedPersona = initialPersona;
    let personaRequest = null;
    let lockedPersonaControls = [];

    function setPersonaPending(pending) {
        if (pending === Boolean(lockedPersonaControls.length)) return;
        if (pending) {
            // Keep URLs and unrelated fields editable while protecting settings
            // that the incoming persona will replace. Other personas stay selectable.
            const fields = Object.keys(personaFieldKeys).map(name => {
                const control = form.elements.namedItem(name);
                // A quantity or concurrency field also has a slider or a
                // visible input that can replace the underlying named value.
                return control?.closest('#crawl-affinity, .crawl-limit-field, .permissions-field, .url-filters-toggle') || control;
            }).filter(Boolean);
            const sections = [...form.querySelectorAll('#plugin-settings, #id_config_container')];
            const presets = [...form.querySelectorAll('.preset-btn[data-preset], .select-all-btn')];
            lockedPersonaControls = [...fields, ...sections, ...presets].filter(el => !el.inert);
        }
        for (const control of lockedPersonaControls) control.inert = pending;
        if (pending) {
            personaSelect.setAttribute('aria-busy', 'true');
            submitButton.setAttribute('aria-disabled', 'true');
        } else {
            lockedPersonaControls = [];
            personaSelect.removeAttribute('aria-busy');
            submitButton.removeAttribute('aria-disabled');
        }
    }

    function embeddedPersona(name) {
        if (!Object.hasOwn(personaConfigData.personas, name)) return null;
        const persona = personaConfigData.personas[name];
        return {
            config: persona.config,
            effective_config: {...personaConfigData.common.effective_config, ...persona.effective_config},
            binary_urls: {...personaConfigData.common.binary_urls, ...persona.binary_urls},
        };
    }

    async function selectPersona(name, onApplied = saveFormState, reapply = false) {
        personaRequest?.abort();
        personaRequest = null;
        personaStatus.textContent = '';
        if (!name || (name === appliedPersona && !reapply)) {
            setPersonaPending(false);
            onApplied();
            return;
        }
        personaSelect.value = name;
        const configuredPersona = embeddedPersona(name);
        if (configuredPersona) {
            applyPersonaConfig(name, configuredPersona);
            rememberPersona(name);
            setPersonaPending(false);
            onApplied();
            return;
        }

        const request = new AbortController();
        personaRequest = request;
        setPersonaPending(true);
        personaStatus.textContent = 'Loading persona settings…';
        const url = new URL(location.pathname, location.origin);
        url.searchParams.set('persona_config', name);
        try {
            const response = await fetch(url, {signal: request.signal});
            if (!response.ok) throw new Error('Could not load persona.');
            const persona = await response.json();
            if (personaRequest !== request) return;
            applyPersonaConfig(name, persona);
            rememberPersona(name);
            personaStatus.textContent = '';
        } catch (_) {
            if (personaRequest !== request) return;
            personaSelect.value = appliedPersona;
            personaStatus.textContent = 'Could not load persona settings. Select the persona again to retry.';
        }
        personaRequest = null;
        setPersonaPending(false);
        onApplied();
    }

    function dispatchChange(el) {
        el.dispatchEvent(new Event('input', { bubbles: true }));
        el.dispatchEvent(new Event('change', { bubbles: true }));
    }

    function getSavedFormState() {
        try {
            const state = JSON.parse(localStorage.getItem(STORAGE_KEY) || '{}');
            return state && typeof state === 'object' ? state : {};
        } catch (e) {
            return {};
        }
    }

    function getStoredPluginPreference(pluginName) {
        if (!pluginName) return false;
        const state = getSavedFormState();
        const key = `search_plugins:${pluginName}`;
        if (!Object.prototype.hasOwnProperty.call(state, key)) {
            return null;
        }
        return Boolean(state[key]);
    }

    function getRequiredSearchCheckbox() {
        if (!requiredSearchPlugin) return null;
        return document.querySelector(`.plugin-section-toggle[value="${requiredSearchPlugin}"]`);
    }

    function getConfigEditorRows() {
        return document.getElementById('id_config_rows');
    }

    function getConfigUpdater() {
        return window.updateHiddenField_id_config || null;
    }

    function findConfigRow(key) {
        const rows = getConfigEditorRows();
        if (!rows) return null;
        const matches = Array.from(rows.querySelectorAll('.key-value-row')).filter(row => {
            const keyInput = row.querySelector('.kv-key');
            return keyInput && keyInput.value.trim() === key;
        });
        return matches.length ? matches[0] : null;
    }

    function addConfigRow() {
        if (typeof window.addKeyValueRow_id_config !== 'function') return null;
        window.addKeyValueRow_id_config();
        const rows = getConfigEditorRows();
        return rows ? rows.lastElementChild : null;
    }

    function setConfigRow(key, value) {
        const rows = getConfigEditorRows();
        const updater = getConfigUpdater();
        if (!rows || !updater) return;

        let row = findConfigRow(key);
        if (value === undefined || value === null || value === '') {
            if (row) {
                row.remove();
                updater();
            }
            return;
        }

        if (!row) {
            row = addConfigRow();
        }
        if (!row) return;

        const keyInput = row.querySelector('.kv-key');
        const valueInput = row.querySelector('.kv-value');
        if (!keyInput || !valueInput) return;

        keyInput.value = key;
        valueInput.value = typeof value === 'string' ? value : JSON.stringify(value);
        keyInput.dispatchEvent(new Event('input', { bubbles: true }));
        valueInput.dispatchEvent(new Event('input', { bubbles: true }));
        updater();
    }

    function replaceConfigRows(config) {
        const rows = getConfigEditorRows();
        const updater = getConfigUpdater();
        if (!rows || !updater || !config || typeof config !== 'object') return;
        Array.from(rows.querySelectorAll('.key-value-row')).forEach(row => row.remove());
        Object.entries(config).forEach(([key, value]) => setConfigRow(key, value));
        if (!rows.querySelector('.key-value-row')) addConfigRow();
        updater();
    }

    function isTruthyConfigValue(value) {
        return value === true || value === 'true' || value === '1' || value === 'on' || value === 1;
    }

    function syncSectionTogglesFromEffectiveConfig(effectiveConfig) {
        document.querySelectorAll('.plugin-card[data-plugin-enabled-key]').forEach(card => {
            const enabledKey = card.dataset.pluginEnabledKey;
            if (!enabledKey || !Object.prototype.hasOwnProperty.call(effectiveConfig, enabledKey)) return;
            const sectionToggle = card.querySelector('.plugin-section-toggle');
            if (!sectionToggle) return;
            sectionToggle.checked = isTruthyConfigValue(effectiveConfig[enabledKey]);
        });
        document.querySelectorAll('.plugin-config-form').forEach(settings => settings.dispatchEvent(new Event('plugin-config-updated')));
    }

    // Browser import opens in a separate tab. Refresh the choices without
    // reloading the draft or switching to the newly imported persona.
    const refreshPersonas = document.getElementById('refresh-personas');
    form.querySelector('.persona-import-btn')?.addEventListener('click', () => {
        refreshPersonas.hidden = false;
    });
    refreshPersonas?.addEventListener('click', async () => {
        refreshPersonas.disabled = true;
        try {
            // Reuse Add's permission-filtered choices. The
            // general personas API is paginated and includes config data.
            const response = await fetch(location.pathname);
            if (!response.ok) throw new Error();
            const fresh = new DOMParser().parseFromString(await response.text(), 'text/html');
            const profiles = fresh.querySelector('#id_persona');
            if (!profiles) throw new Error();
            const selected = personaSelect.value;
            if (![...profiles.options].some(option => option.value === selected)) throw new Error();
            personaSelect.replaceChildren(...profiles.options);
            personaSelect.value = selected;
            if (personaSelect.length > 1) form.querySelector('.persona-help')?.remove();
            refreshPersonas.hidden = true;
            personaSelect.focus();
        } catch {
            personaStatus.textContent = 'Could not refresh personas. Reload to try again.';
        } finally {
            refreshPersonas.disabled = false;
        }
    });

    function updatePersonaButtonHighlights(personaName) {
        document.querySelectorAll('.persona-preset-btn').forEach(btn => {
            const isActive = (btn.dataset.persona || '') === (personaName || '');
            btn.classList.toggle('persona-preset-btn-active', isActive);
            btn.setAttribute('aria-pressed', isActive ? 'true' : 'false');
        });
    }

    function applyPersonaConfig(personaName, {config, effective_config: effectiveConfig, binary_urls: binaryUrls}) {
        appliedPersona = personaName;
        form.dataset.defaultDenylist = effectiveConfig.DEFAULT_URL_DENYLIST ?? '';
        updatePersonaButtonHighlights(personaName);
        if (affinity) {
            affinity.value = effectiveConfig.CRAWL_AFFINITY || '';
            affinity.dispatchEvent(new Event('archivebox:load'));
        }
        const concurrencyInput = document.querySelector('input[name="crawl_max_concurrent_snapshots"]');
        const concurrencyValue = effectiveConfig.CRAWL_MAX_CONCURRENT_SNAPSHOTS;
        if (concurrencyInput && concurrencyValue !== undefined && concurrencyValue !== null) {
            concurrencyInput.value = concurrencyValue;
            concurrencyInput.dispatchEvent(new Event('input', {bubbles: true}));
        }
        const deleteAfterInput = document.querySelector('input[name="delete_after"]');
        const deleteAfterValue = effectiveConfig.DELETE_AFTER;
        if (deleteAfterInput && deleteAfterValue !== undefined && deleteAfterValue !== null) {
            deleteAfterInput.value = deleteAfterValue || '0';
            deleteAfterInput.dispatchEvent(new Event('input', {bubbles: true}));
        }
        const timeoutInput = document.querySelector('input[name="timeout"]');
        const timeoutValue = effectiveConfig.TIMEOUT;
        if (timeoutInput && timeoutValue !== undefined && timeoutValue !== null) {
            timeoutInput.value = timeoutValue || '0';
            timeoutInput.dispatchEvent(new Event('input', {bubbles: true}));
        }
        const permissionsField = form.elements.namedItem('permissions');
        const permissionsValue = effectiveConfig.PERMISSIONS;
        if (permissionsField && permissionsValue) {
            permissionsField.value = permissionsValue;
            permissionsField.dispatchEvent(new Event('input', {bubbles: true}));
        }
        const onlyNewInput = document.querySelector('input[name="url_filters_only_new"]');
        const onlyNewValue = effectiveConfig.ONLY_NEW;
        if (onlyNewInput && onlyNewValue !== undefined && onlyNewValue !== null) {
            onlyNewInput.checked = Boolean(onlyNewValue);
        }
        // Add submits URL rules through the multiline inputs in Crawl limits.
        // A second copy in Custom config overrides loses newlines.
        const overrides = {...config};
        const pluginValues = {...effectiveConfig};
        delete overrides.ONLY_NEW;
        delete overrides.PERMISSIONS;
        for (const name of Object.keys(ruleSummaries)) {
            const input = form.elements[name];
            const key = input.dataset.configKey;
            const inherited = input.value === input.defaultValue;
            input.defaultValue = overrides[key] || '';
            if (inherited) input.value = input.defaultValue;
            input.dispatchEvent(new Event('change'));
            delete overrides[key];
            // Preserve drafts and avoid copying machine defaults over them.
            delete pluginValues[key];
        }
        window.archiveboxSetPluginConfigValues?.(pluginValues, binaryUrls);
        syncSectionTogglesFromEffectiveConfig(effectiveConfig);
        replaceConfigRows(overrides);
        queueSummaries();
        updateChromeToggleButton();
        queueURLPreview();
    }

    function applyRequiredSearchPlugin(preferredValue = undefined) {
        const requiredCheckbox = getRequiredSearchCheckbox();
        if (!requiredCheckbox) return;
        const storedPreference = preferredValue === undefined
            ? getStoredPluginPreference(requiredSearchPlugin)
            : preferredValue;
        if (storedPreference === false) return;
        if (storedPreference === true || !requiredCheckbox.checked) {
            requiredCheckbox.checked = true;
            dispatchChange(requiredCheckbox);
        }
    }

    function parensAreMatched(string, openChar = '(', closeChar = ')') {
        let count = 0;
        for (const char of string) {
            if (char === openChar) count += 1;
            else if (char === closeChar) count -= 1;
            if (count < 0) return false;
        }
        return count === 0;
    }

    function fixURLFromMarkdown(url) {
        let trimmedURL = url;
        while (trimmedURL && !parensAreMatched(trimmedURL)) {
            trimmedURL = trimmedURL.slice(0, -1);
        }

        urlValidationRegex.lastIndex = 0;
        return urlValidationRegex.test(trimmedURL) ? trimmedURL : url;
    }

    function nextEmbeddedURLIndex(url) {
        const httpIndex = url.indexOf('http://', 1);
        const httpsIndex = url.indexOf('https://', 1);
        if (httpIndex === -1) return httpsIndex;
        if (httpsIndex === -1) return httpIndex;
        return Math.min(httpIndex, httpsIndex);
    }

    function splitCombinedURLMatch(url) {
        const parts = [];
        let offset = 0;

        while (true) {
            const nextIndex = nextEmbeddedURLIndex(url);
            if (nextIndex === -1 || url[nextIndex - 1] !== ',') {
                parts.push({ offset, url });
                return parts;
            }

            parts.push({ offset, url: url.slice(0, nextIndex - 1) });
            offset += nextIndex;
            url = url.slice(nextIndex);
        }
    }

    function escapeHTML(text) {
        const div = document.createElement('div');
        div.textContent = text;
        return div.innerHTML;
    }

    function splitFilterPatterns(value) {
        const seen = new Set();
        return String(value || '')
            .split(/\r?\n+/)
            .map(pattern => pattern.trim())
            .filter(pattern => {
                if (!pattern || seen.has(pattern)) {
                    return false;
                }
                seen.add(pattern);
                return true;
            });
    }

    function escapeRegex(text) {
        return String(text || '').replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    }

    function buildExactURLRegex(url) {
        return `^${escapeRegex(url)}$`;
    }

    function buildDomainPattern(url) {
        const normalized = normalizeDomain(url);
        return normalized || '';
    }

    function getURLExtension(url) {
        try {
            const parsed = new URL(url);
            const pathname = parsed.pathname || '';
            const lastSegment = pathname.split('/').pop() || '';
            const match = lastSegment.match(/(\.[A-Za-z0-9]{1,16})$/);
            return match ? match[1].toLowerCase() : '';
        } catch (error) {
            return '';
        }
    }

    function buildExtensionPattern(url) {
        const extension = getURLExtension(url);
        if (!extension) {
            return '';
        }
        return `^https?://.+${escapeRegex(extension)}(?:[?#].*)?$`;
    }

    function normalizeDomain(value) {
        let candidate = String(value || '').trim().toLowerCase();
        if (!candidate) {
            return '';
        }
        if (!candidate.includes('://') && !candidate.includes('/')) {
            candidate = 'https://' + candidate.replace(/^\.+/, '');
        }
        try {
            const parsed = new URL(candidate);
            if (!parsed.hostname) {
                return '';
            }
            return parsed.port ? `${parsed.hostname}_${parsed.port}` : parsed.hostname;
        } catch (error) {
            return '';
        }
    }

    function isSimpleFilterPattern(pattern) {
        return /^[\w.*:-]+$/.test(pattern);
    }

    function patternMatchesURL(url, pattern) {
        const normalizedPattern = String(pattern || '').trim();
        if (!normalizedPattern) {
            return false;
        }

        if (isSimpleFilterPattern(normalizedPattern)) {
            const wildcardOnlySubdomains = normalizedPattern.startsWith('*.');
            const normalizedDomain = normalizeDomain(
                wildcardOnlySubdomains ? normalizedPattern.slice(2) : normalizedPattern
            );
            const normalizedURLDomain = normalizeDomain(url);
            if (!normalizedDomain || !normalizedURLDomain) {
                return false;
            }

            const patternHost = normalizedDomain.split('_', 1)[0];
            const urlHost = normalizedURLDomain.split('_', 1)[0];

            if (wildcardOnlySubdomains) {
                return urlHost.endsWith(`.${patternHost}`);
            }
            if (normalizedURLDomain === normalizedDomain) {
                return true;
            }
            return urlHost === patternHost || urlHost.endsWith(`.${patternHost}`);
        }

        try {
            return new RegExp(normalizedPattern).test(url);
        } catch (error) {
            return false;
        }
    }

    function getFilterState(url, presets) {
        const matches = pattern => pattern.startsWith('preset:') ? presets?.includes(pattern) : patternMatchesURL(url, pattern);
        // Inherited rules are edited on the machine or persona, never copied
        // into the crawl's additional exclusions.
        if (splitFilterPatterns(form.dataset.defaultDenylist).some(matches)) {
            return {status: 'denied', message: 'Matches an exclusion.', inherited: true};
        }
        const allowPatterns = splitFilterPatterns(form.elements.url_filters_allowlist.value);
        const denyPatterns = splitFilterPatterns(form.elements.url_filters_denylist.value);

        const matchedDenyPattern = denyPatterns.find(matches);
        const matchedAllowPattern = allowPatterns.find(matches);
        if (matchedDenyPattern) {
            return {
                status: 'denied',
                message: matchedAllowPattern ? 'In scope, but explicitly excluded.' : 'Matches an exclusion.',
                pattern: matchedDenyPattern,
            };
        }

        if (allowPatterns.length) {
            if (matchedAllowPattern) {
                return {
                    status: 'allowlisted',
                    message: 'Within crawl scope.',
                    pattern: matchedAllowPattern,
                };
            }
            return {
                status: 'filtered',
                message: 'Outside crawl scope.',
            };
        }

        return {
            status: 'neutral',
            message: 'No URL filters applied',
        };
    }

    function getCurrentDenyPatterns() {
        return splitFilterPatterns(form.elements.url_filters_denylist.value);
    }

    function getMaxURLsLimit() {
        if (!maxURLsInput) {
            return 0;
        }
        const rawValue = String(maxURLsInput.value || '').trim();
        if (!rawValue) {
            return 0;
        }
        const parsed = parseInt(rawValue, 10);
        return Number.isFinite(parsed) && parsed > 0 ? parsed : 0;
    }

    function applyMaxURLsLimit(matches) {
        const limit = getMaxURLsLimit();
        if (!limit) {
            return matches;
        }

        let allowedCount = 0;
        return matches.map(match => {
            if (match.filter.status === 'denied' || match.filter.status === 'filtered') {
                return match;
            }
            if (allowedCount < limit) {
                allowedCount += 1;
                return match;
            }
            return {
                ...match,
                filter: {
                    status: 'limited',
                    message: `Excluded by max_urls limit (${limit})`,
                },
            };
        });
    }

    function hasDenyPattern(pattern) {
        return !!pattern && getCurrentDenyPatterns().includes(pattern);
    }

    function findURLStarts(text) {
        const starts = [];
        let index = text.indexOf('http');
        while (index !== -1) {
            if (text.startsWith('http://', index) || text.startsWith('https://', index)) {
                starts.push(index);
            }
            index = text.indexOf('http', index + 4);
        }
        return starts;
    }

    function extractURLs(text, limit = Infinity) {
        const urls = [];
        const skippedStarts = new Set();

        for (const start of findURLStarts(text)) {
            if (skippedStarts.has(start)) {
                continue;
            }

            const candidate = text.slice(start);
            const match = (urlMatchRegex && candidate.match(urlMatchRegex)) || candidate.match(fallbackURLMatchRegex);
            const rawURL = fixURLFromMarkdown((match && match[0]) || '');
            if (!rawURL) {
                continue;
            }

            for (const part of splitCombinedURLMatch(rawURL)) {
                if (!part.url) {
                    continue;
                }
                const partStart = start + part.offset;
                const end = partStart + part.url.length;
                if (part.offset) {
                    skippedStarts.add(partStart);
                }
                urls.push({ url: part.url, start: partStart, end });
                if (urls.length >= limit) return urls;
            }
        }

        return urls;
    }

    function buildSegmentStyle(activeMatches) {
        if (!activeMatches.length) {
            return '';
        }

        const isDenied = activeMatches.some(match => match.filter.status === 'denied');

        if (activeMatches.length === 1) {
            const color = urlPalette[activeMatches[0].colorIndex];
            const backgrounds = [];
            if (isDenied) {
                backgrounds.push('linear-gradient(180deg, transparent 0 44%, rgba(180, 35, 24, 0.72) 44% 56%, transparent 56% 100%)');
            }
            backgrounds.push(color.bg);
            return `background:${backgrounds.join(', ')}; box-shadow: inset 0 -1px 0 ${color.border};`;
        }

        const stripeSize = 100 / activeMatches.length;
        const stripes = activeMatches.map((match, index) => {
            const color = urlPalette[match.colorIndex];
            const start = (index * stripeSize).toFixed(2);
            const end = ((index + 1) * stripeSize).toFixed(2);
            return `${color.bg} ${start}% ${end}%`;
        }).join(', ');
        const borderShadows = activeMatches.map((match, index) => {
            const color = urlPalette[match.colorIndex];
            return `inset 0 ${index + 1}px 0 ${color.border}`;
        }).join(', ');
        const backgrounds = [];
        if (isDenied) {
            backgrounds.push('linear-gradient(180deg, transparent 0 44%, rgba(180, 35, 24, 0.72) 44% 56%, transparent 56% 100%)');
        }
        backgrounds.push(`linear-gradient(180deg, ${stripes})`);
        return `background:${backgrounds.join(', ')}; box-shadow: ${borderShadows};`;
    }

    function renderHighlightLayer(text, matches) {
        if (!text) {
            urlHighlightLayer.innerHTML = '&nbsp;';
            return;
        }

        const boundaries = new Set([0, text.length]);
        matches.forEach(match => {
            boundaries.add(match.start);
            boundaries.add(match.end);
        });

        const sortedBoundaries = Array.from(boundaries).sort((left, right) => left - right);
        const html = [];

        for (let index = 0; index < sortedBoundaries.length - 1; index += 1) {
            const start = sortedBoundaries[index];
            const end = sortedBoundaries[index + 1];
            const segment = text.slice(start, end);
            const activeMatches = matches.filter(match => match.start < end && match.end > start);

            if (!activeMatches.length) {
                html.push(escapeHTML(segment));
                continue;
            }

            html.push(
                `<span class="url-highlight-segment" style="${buildSegmentStyle(activeMatches)}">${escapeHTML(segment)}</span>`
            );
        }

        if (text.endsWith('\n')) {
            html.push('\n');
        }

        urlHighlightLayer.innerHTML = html.join('');
    }

    const previewToggle = document.getElementById('url-preview-toggle');
    let previewOpen;
    function showPreview(open) {
        detectedURLsPanel.hidden = !open;
        previewToggle.setAttribute('aria-expanded', String(open));
    }
    previewToggle.addEventListener('click', () => {
        previewOpen = detectedURLsPanel.hidden;
        showPreview(previewOpen);
    });

    function renderDetectedURLs(matches, hasMore = false) {
        // Avoid resizing the editor halfway through typing a single URL. Open
        // automatically for batches and filter decisions until the user chooses.
        previewToggle.disabled = !matches.length;
        if (!matches.length) previewOpen = undefined;
        showPreview(previewOpen ?? (matches.length > 1 || matches.some(match => match.filter.status !== 'neutral')));
        if (!matches.length) {
            detectedURLsSummary.textContent = 'No URLs yet';
            detectedURLsList.innerHTML = '<div class="detected-urls-empty">Paste URLs, markdown, JSON, or prose to preview matches here.</div>';
            return;
        }

        const summary = {
            allowlisted: matches.filter(match => match.filter.status === 'allowlisted').length,
            denied: matches.filter(match => match.filter.status === 'denied').length,
            filtered: matches.filter(match => match.filter.status === 'filtered').length,
            limited: matches.filter(match => match.filter.status === 'limited').length,
        };
        summary.total = matches.length;
        const summaryParts = [];
        if (summary.allowlisted) summaryParts.push(`${summary.allowlisted} allowed`);
        if (summary.denied) summaryParts.push(`${summary.denied} denied`);
        if (summary.filtered) summaryParts.push(`${summary.filtered} filtered`);
        if (summary.limited) summaryParts.push(`${summary.limited} over limit`);
        summaryParts.push(`${hasMore && summary.total === 100 ? '>' : ''}${summary.total} total`);
        detectedURLsSummary.textContent = summaryParts.join(' • ');

        detectedURLsList.innerHTML = matches.map(match => {
            const color = urlPalette[match.colorIndex];
            const messageHTML = match.filter.status === 'neutral'
                ? ''
                : `<div class="detected-url-message" title="${escapeHTML(match.filter.pattern || '').replaceAll('"', '&quot;')}">${escapeHTML(match.filter.message)}</div>`;
            const exactPattern = buildExactURLRegex(match.url);
            const domainPattern = buildDomainPattern(match.url);
            const extensionPattern = buildExtensionPattern(match.url);
            const controls = [
                {
                    pattern: exactPattern,
                    active: hasDenyPattern(exactPattern),
                    label: 'URL',
                    titleAdd: 'Exclude this URL',
                    titleRemove: 'Remove the exclusion for this URL',
                },
                {
                    pattern: domainPattern,
                    active: hasDenyPattern(domainPattern),
                    label: 'Domain',
                    titleAdd: 'Exclude this domain',
                    titleRemove: 'Remove the exclusion for this domain',
                },
                {
                    pattern: extensionPattern,
                    active: hasDenyPattern(extensionPattern),
                    label: getURLExtension(match.url) || 'EXT',
                    titleAdd: 'Exclude this file type',
                    titleRemove: 'Remove the exclusion for this file type',
                },
            ].filter(control => control.pattern);
            // Undo the matching exclusion at its original scope. An include
            // rule cannot override a deny rule, which always takes priority.
            const excluded = controls.filter(control => control.active);
            const filtered = match.filter.status === 'filtered';
            const action = excluded.length ? 'Remove exclusion' : filtered ? 'Add to scope' : 'Exclude';
            // A custom rule can cover many pages. Let the user inspect the
            // specific match before changing which other pages are excluded.
            const customExclusion = match.filter.status === 'denied' && !excluded.length;
            const controlsHTML = match.filter.inherited ? '' : customExclusion
                ? `<button type="button" class="detected-url-toggle-btn" data-edit-exclusion="${escapeHTML(match.filter.pattern).replaceAll('"', '&quot;')}">Edit exclusion</button>`
                : (excluded.length ? excluded : controls).map(control => {
                    const title = filtered ? 'Add ' + control.label + ' to crawl scope' : control.active ? control.titleRemove : control.titleAdd;
                    return `
                        <button
                            type="button"
                            class="detected-url-toggle-btn ${control.active ? 'detected-url-toggle-btn-active' : 'detected-url-toggle-btn-inactive'}"
                            data-pattern="${escapeHTML(control.pattern).replaceAll('"', '&quot;')}"
                            data-active="${control.active ? '1' : '0'}"
                            title="${title}" aria-pressed="${control.active}"
                        >${escapeHTML(control.label)}</button>
                    `;
                }).join('');
            return `
                <div class="detected-url-item detected-url-${match.filter.status}" style="--detected-url-bg:${color.bg}; --detected-url-border:${color.border};">
                    <div class="detected-url-topline">
                        <div class="detected-url-number">${match.number}</div>
                        <div class="detected-url-controls">${customExclusion ? '' : action} ${controlsHTML}</div>
                    </div>
                    <div class="detected-url-body">
                        <code class="detected-url-value">${escapeHTML(match.url)}</code>
                        ${messageHTML}
                    </div>
                </div>
            `;
        }).join('');
    }

    function dedupeMatchesForFilterView(matches) {
        const seen = new Set();
        return matches.filter(match => {
            if (seen.has(match.url)) {
                return false;
            }
            seen.add(match.url);
            return true;
        }).map((match, index) => ({
            ...match,
            number: index + 1,
        }));
    }

    function setFilterPatternEntry(field, pattern, add) {
        if (!pattern) {
            return;
        }
        const existingPatterns = splitFilterPatterns(field.value);
        const nextPatterns = add
            ? (existingPatterns.includes(pattern) ? existingPatterns : [...existingPatterns, pattern])
            : existingPatterns.filter(existingPattern => existingPattern !== pattern);
        field.value = nextPatterns.join('\n');
        dispatchChange(field);
    }

    let scrollTop = 0;
    let scrollLeft = 0;
    function syncHighlightScroll() {
        scrollTop = urlTextarea.scrollTop;
        scrollLeft = urlTextarea.scrollLeft;
        urlHighlightLayer.scrollTop = scrollTop;
        urlHighlightLayer.scrollLeft = scrollLeft;
    }

    let previewRequest;
    let previewInput;
    let originalPreviewFile;
    let previewResult;
    let previewQueued = false;
    let presetRequest;
    async function previewPresets(urls, signal) {
        // Reuse the authenticated Test URLs matcher for the bounded preview.
        // This keeps the host lists, route regexes and SHA-256 handling in sync
        // even when Web Crypto isn't available on an HTTP installation.
        const patterns = [form.dataset.defaultDenylist, form.elements.url_filters_allowlist.value, form.elements.url_filters_denylist.value];
        const presets = splitFilterPatterns(patterns.join('\n')).filter(pattern => pattern.startsWith('preset:'));
        if (!urls.length || !presets.length || !editorTemplate.hasAttribute('data-can-compose')) return;
        const response = await fetch(filterGrid.querySelector('.config-url-rules').dataset.previewUrl, {
            method: 'POST', signal,
            headers: {'Content-Type': 'application/json', 'X-CSRFToken': form.elements.csrfmiddlewaretoken.value},
            body: JSON.stringify({urls: urls.join('\n'), allowlist: presets.join('\n'), default_denylist: ''}),
        });
        if (!response.ok) throw new Error('Unable to preview presets.');
        const data = await response.json();
        return new Map(data.results.map(row => [row.url, row.allow_matches]));
    }
    function queueURLPreview() {
        // A persona, URL filter, or restored form can update several inputs together.
        // Render their final values once, before the browser's next paint.
        if (previewQueued) return;
        previewQueued = true;
        queueMicrotask(updateURLPreview);
    }
    async function updateURLPreview() {
        previewQueued = false;
        presetRequest?.abort();
        const {signal} = presetRequest = new AbortController();
        // Previewing partial uploads competes with the workbook request needed to finish reading them.
        // Appending plain sitemap URLs would invalidate JSON or CSV imports.
        wholeDomain.disabled = true;
        if (pendingFileReads) return;
        // Preview work must stay bounded even for multi-megabyte
        // exports. The textarea is submitted unchanged to the CLI.
        const text = urlTextarea.value;
        const inputChanged = previewInput !== text;
        const file = inputChanged && originalPreviewFile?.text === text ? originalPreviewFile.file : null;
        originalPreviewFile = null;
        // A complete URL on the first line cannot be the JSON opener or a CSV header.
        const firstURLLine = /^[\ufeff \t\r\n]*https?:\/\/[^\s,"]+[ \t]*(?:\r?\n|$)/i.exec(text.slice(0, 8192));
        const plainURL = firstURLLine && (text.length <= 8192 || firstURLLine[0].endsWith('\n'));
        let parsed = null;
        if (text && !plainURL) {
            if (inputChanged) {
                previewRequest?.abort();
                previewRequest = new AbortController();
                previewInput = text;
                const body = new FormData();
                if (file) body.set('url', file, 'input.txt');
                else body.set('url', text);
                body.set('preview', '1');
                body.set('csrfmiddlewaretoken', document.querySelector('[name=csrfmiddlewaretoken]').value);
                previewResult = fetch(location.pathname, {method: 'POST', body, signal: previewRequest.signal})
                    .then(response => {if (!response.ok) throw new Error('Could not preview URLs.'); return response.json();});
            }
            try { parsed = await previewResult; }
            catch (error) {
                if (error.name !== 'AbortError' && urlTextarea.value === text) {
                    // Never leave a previous input's deny controls on a failed preview.
                    renderDetectedURLs([]);
                    urlCounter.textContent = error.message;
                    urlCounter.className = 'url-counter';
                    urlHighlightLayer.replaceChildren();
                }
                return;
            }
            if (urlTextarea.value !== text) return;
        } else {
            previewRequest?.abort();
            previewInput = '';
        }
        const previewText = text.slice(0, 50000);
        wholeDomain.disabled = Boolean(parsed?.format);
        const previewMatches = parsed?.format
            ? parsed.urls.map(url => ({url}))
            : extractURLs(previewText, 101).filter(match => text.length <= 50000 || match.end < previewText.length);
        const truncated = text.length > 50000 || previewMatches.length > 100;
        if (signal.aborted) return;
        const visible = previewMatches.slice(0, 100);
        let presetMatches;
        try {
            presetMatches = await previewPresets(visible.map(match => match.url), signal);
        } catch {
            if (signal.aborted) return;
            urlCounter.textContent = 'Unable to preview presets.';
            urlHighlightLayer.replaceChildren();
            detectedURLsList.replaceChildren();
            return;
        }
        if (signal.aborted) return;
        const matches = visible.map((match, index) => ({
            ...match,
            number: index + 1,
            colorIndex: index % urlPalette.length,
            filter: getFilterState(match.url, presetMatches?.get(match.url)),
        }));
        const uniqueMatches = dedupeMatchesForFilterView(matches);
        const limitedMatches = applyMaxURLsLimit(uniqueMatches);
        const count = matches.length;
        urlCounter.textContent = `${count} URL${count !== 1 ? 's' : ''} ${truncated ? 'in preview' : 'detected'}`;
        urlCounter.className = count > 0 ? 'url-counter url-counter-positive' : 'url-counter';
        // Avoid duplicating the full input in a highlighted DOM tree.
        renderHighlightLayer(text.length > 50000 || parsed?.format ? '' : text, matches);
        renderDetectedURLs(limitedMatches, previewMatches.length > 100);
        // Replacing highlighted text can clamp its scroll position. Read offsets
        // on scroll only: reading the textarea here forces layout on every edit.
        if (scrollTop) urlHighlightLayer.scrollTop = scrollTop;
        if (scrollLeft) urlHighlightLayer.scrollLeft = scrollLeft;
    }

    const fileInput = document.getElementById('url-file-input');
    const uploadButton = document.getElementById('url-upload-button');
    const uploadStatus = document.getElementById('url-upload-status');
    const editURLList = document.getElementById('edit-url-list');
    const urlEditorShell = urlTextarea.closest('.url-editor-shell');
    const bulkUploadSize = 8 * 1024 * 1024;
    const importUpload = document.getElementById('import-upload');
    let pendingFileReads = 0;
    let fileReadQueue = Promise.resolve();

    function setUploadStatus(message, warning = false) {
        uploadStatus.textContent = message;
        uploadStatus.classList.toggle('url-upload-warning', warning);
    }

    function deferURLList(deferred) {
        urlEditorShell.hidden = deferred;
        editURLList.hidden = !deferred;
    }

    editURLList.addEventListener('click', () => {
        deferURLList(false);
        urlTextarea.focus();
    });
    urlTextarea.form.addEventListener('reset', () => {
        if (!urlEditorShell.hidden) return;
        deferURLList(false);
        setUploadStatus('');
        queueMicrotask(queueURLPreview);
    });

    function importURLFiles(files) {
        if (!files.length) return;
        // Keep Bulk Import open if the picker was cancelled. Show the draft and any read errors together.
        showImport(false);
        pendingFileReads++;
        setUploadStatus('Reading files…');
        const errors = [];
        fileReadQueue = fileReadQueue.then(async function() {
            for (const file of files) {
                try {
                    let text;
                    const isWorkbook = /\.xlsx$/i.test(file.name);
                    if (isWorkbook) {
                        // A workbook stores labeled hyperlinks separately from its cell text.
                        const body = new FormData();
                        body.set('preview', '1');
                        body.set('workbook', file);
                        body.set('csrfmiddlewaretoken', form.elements.csrfmiddlewaretoken.value);
                        const response = await fetch(location.pathname, {method: 'POST', body});
                        if (!response.ok) {
                            errors.push(`${file.name}: could not read the workbook.`);
                            continue;
                        }
                        text = (await response.json()).urls.join('\n');
                    } else {
                        text = await file.text();
                    }
                    // oxlint-disable-next-line no-control-regex -- Detect binary uploads by their non-text control bytes.
                    if (/[\u0000-\u0008\u000e-\u001f]/.test(text)) {
                        errors.push(`${file.name}: could not read as text. Use a text or bookmarks export.`);
                        continue;
                    }
                    if (!/https?:\/\//i.test(text)) {
                        errors.push(`${file.name}: no URLs found.`);
                    }
                    if (!text) continue;
                    // Keep the full form value without laying out a large export before preview.
                    if (file.size >= bulkUploadSize) deferURLList(true);
                    const previousText = urlTextarea.value;
                    urlTextarea.value = previousText + (previousText && !previousText.endsWith('\n') ? '\n' : '') + text;
                    // The unchanged file is already a Blob. Multipart text would encode the whole export again on the renderer thread.
                    originalPreviewFile = !previousText && !isWorkbook && files.length === 1 && file.size >= bulkUploadSize
                        ? {file, text: urlTextarea.value}
                        : null;
                    urlTextarea.dispatchEvent(new Event('input', { bubbles: true }));
                    urlTextarea.dispatchEvent(new Event('change', { bubbles: true }));
                } catch (error) {
                    errors.push(`${file.name}: could not import this file. Try selecting it again.`);
                }
            }
            (urlEditorShell.hidden ? editURLList : urlTextarea).focus();
        }).catch(function() {
            errors.push('File import failed. Try selecting the files again.');
        }).finally(function() {
            pendingFileReads--;
            if (!pendingFileReads) queueURLPreview();
            setUploadStatus(
                errors.length ? errors.join(' ') : (pendingFileReads ? 'Reading files…' : 'File text added.'),
                errors.length > 0,
            );
        });
    }

    importUpload.addEventListener('click', () => fileInput.click());
    uploadButton.addEventListener('click', () => fileInput.click());
    fileInput.addEventListener('change', function() {
        const files = Array.from(fileInput.files);
        fileInput.value = '';
        importURLFiles(files);
    });
    uploadButton.disabled = false;
    document.addEventListener('dragover', function(event) {
        if (!Array.from(event.dataTransfer.types).includes('Files')) return;
        event.preventDefault();
        event.dataTransfer.dropEffect = 'copy';
        form.classList.add('url-file-dragover');
    });
    document.addEventListener('dragleave', function(event) {
        if (!event.relatedTarget) form.classList.remove('url-file-dragover');
    });
    document.addEventListener('drop', function(event) {
        form.classList.remove('url-file-dragover');
        if (!Array.from(event.dataTransfer.types).includes('Files')) return;
        event.preventDefault();
        importURLFiles(Array.from(event.dataTransfer.files));
    });
    urlTextarea.addEventListener('scroll', syncHighlightScroll);
    document.getElementById('add-form').addEventListener('input', function(event) {
        if (
            event.target === urlTextarea ||
            event.target === maxURLsInput ||
            event.target.matches('textarea[name="url_filters_allowlist"]') ||
            event.target.matches('textarea[name="url_filters_denylist"]')
        ) {
            queueURLPreview();
        }
    });

    document.getElementById('add-form').addEventListener('change', function(event) {
        if (
            event.target.matches('textarea[name="url_filters_allowlist"]') ||
            event.target.matches('textarea[name="url_filters_denylist"]') ||
            event.target.matches('input[name="max_urls"]') ||
            event.target.matches('input[name="url_filters_same_domain_only"]') ||
            event.target.matches('input[name="url_filters_subpaths_only"]') ||
            event.target.matches('input[name="url_filters_only_new"]')
        ) {
            queueURLPreview();
        }
    });

    detectedURLsList.addEventListener('click', function(event) {
        const button = event.target.closest('.detected-url-toggle-btn');
        if (!button || button.disabled) {
            return;
        }
        const field = button.closest('.detected-url-filtered') ? form.elements.url_filters_allowlist : form.elements.url_filters_denylist;
        if (button.dataset.editExclusion) {
            const editor = field.closest('.url-filters-column');
            crawlLimits.open = editor.open = true;
            if (button.dataset.editExclusion.startsWith('preset:')) {
                const key = button.dataset.editExclusion.slice('preset:'.length);
                editor.querySelector('[data-preset="' + CSS.escape(key) + '"]')?.focus();
                return;
            }
            editor.querySelector('[aria-controls="' + field.id + '_regex"]').click();
            const regex = editor.querySelector('[data-rule-regex]');
            // WebKit can focus the newly expanded textarea without scrolling
            // it into view. Keep the match above the fixed Save pages button.
            regex.focus({preventScroll: true});
            regex.scrollIntoView({block: 'center'});
            // Match a complete line so /path doesn't select part of /path/sub.
            for (const line of regex.value.matchAll(/[^\n]+/g)) {
                if (line[0].trim() === button.dataset.editExclusion) {
                    regex.setSelectionRange(line.index, line.index + line[0].length);
                    break;
                }
            }
            return;
        }
        setFilterPatternEntry(field, button.dataset.pattern, button.dataset.active !== '1');
    });

    queueURLPreview(); // Initial count + preview

    // Plugin Presets
    const presetConfigs = {
        'text-only': [
            'readability', 'mercury', 'htmltotext', 'title', 'favicon',
            'dom', 'infiniscroll', 'forumdl', 'defuddle', 'trafilatura', 'liteparse',
            'opendataloader', 'staticfile', 'papersdl', 'parse_dom_outlinks',
            'parse_txt_urls', 'headers', 'redirects', 'seo', 'hashes',
        ],
    };
    let applyingPluginPreset = false;

    function applyPluginSelection(checkboxes, isSelected) {
        const requiredSearchPreference = getStoredPluginPreference(requiredSearchPlugin);
        applyingPluginPreset = true;
        try {
            checkboxes.forEach(checkbox => {
                const checked = isSelected(checkbox);
                if (checkbox.checked === checked) return;
                checkbox.checked = checked;
                // Keep each plugin's native widget synchronization.
                dispatchChange(checkbox);
            });
            applyRequiredSearchPlugin(requiredSearchPreference);
        } finally {
            applyingPluginPreset = false;
        }
        // Save once after applying all checkbox changes.
        updateChromeToggleButton();
        saveFormState();
    }

    document.querySelectorAll('.persona-preset-btn').forEach(btn => {
        btn.addEventListener('click', function() {
            if (!personaSelect) return;
            const name = this.dataset.persona || '';
            if (name === appliedPersona && !personaRequest) selectPersona(name, saveFormState, true);
            else {
                personaSelect.value = name;
                dispatchChange(personaSelect);
            }
        });
    });

    document.querySelectorAll('.preset-btn[data-preset]').forEach(btn => {
        btn.addEventListener('click', function() {
            const preset = this.dataset.preset;
            const allCheckboxes = document.querySelectorAll('.plugin-section-toggle');
            if (preset === 'select-all' || preset === 'clear-all' || presetConfigs[preset]) {
                const selected = new Set(presetConfigs[preset] || []);
                applyPluginSelection(allCheckboxes, checkbox => preset === 'select-all' || selected.has(checkbox.value));
            }
        });
    });

    function updateChromeToggleButton() {
        document.querySelectorAll('.select-all-btn').forEach(btn => {
            const group = btn.dataset.group;
            const container = document.getElementById(group + '-plugins');
            if (!container) return;
            const checkboxes = Array.from(container.querySelectorAll('.plugin-section-toggle'));
            const allChecked = checkboxes.length > 0 && checkboxes.every(cb => cb.checked);
            btn.textContent = allChecked ? 'Deselect All Chrome' : 'Select All Chrome';
        });
    }

    document.querySelectorAll('.select-all-btn').forEach(btn => {
        btn.addEventListener('click', function() {
            const group = this.dataset.group;
            const container = document.getElementById(group + '-plugins');
            if (!container) return;

            const checkboxes = Array.from(container.querySelectorAll('.plugin-section-toggle'));
            const allChecked = checkboxes.length > 0 && checkboxes.every(cb => cb.checked);
            applyPluginSelection(checkboxes, () => !allChecked);
        });
    });

    document.querySelectorAll('.plugin-section-toggle').forEach(checkbox => {
        checkbox.addEventListener('change', function() {
            if (applyingPluginPreset) return;
            updateChromeToggleButton();
        });
    });

    // LocalStorage: Save/Load form state excluding URLs
    const STORAGE_KEY = 'archivebox_add_form_state';
    // The quantity widgets change hidden inputs in place, including defaultValue.
    // Keep the original server values so unchanged limits follow future defaults.
    const initialLimits = new Map([...crawlLimits.querySelectorAll('.crawl-limit-field input[name]')].map(el => [el, el.value]));
    const PERSONA_COOKIE = 'archivebox_add_persona';
    let restoringFormState = false;
    let preferredPersona;
    let personaCookie;

    function getPersonaCookie() {
        try {
            const prefix = `${PERSONA_COOKIE}=`;
            const cookie = document.cookie.split(';').map(part => part.trimStart()).find(part => part.startsWith(prefix));
            return cookie && decodeURIComponent(cookie.slice(prefix.length));
        } catch (_) {
            return undefined;
        }
    }

    function rememberPersona(name) {
        preferredPersona = name;
        if (!name || name === personaCookie) return;
        try {
            const action = new URL(form.action);
            if (action.origin !== location.origin || action.pathname.includes(';')) return;
            const secure = location.protocol === 'https:' ? '; Secure' : '';
            document.cookie = `${PERSONA_COOKIE}=${encodeURIComponent(name)}; Path=${action.pathname}; Max-Age=31536000; SameSite=Lax${secure}`;
            personaCookie = name;
        } catch (_) {
            // LocalStorage still restores the persona if cookies are blocked.
        }
    }

    function saveFormState() {
        if (applyingPluginPreset || restoringFormState || personaRequest) return;
        const state = {version: 2, persona: preferredPersona};
        document.querySelectorAll('#add-form input, #add-form textarea, #add-form select').forEach(el => {
            if (!el.name || el === affinity || el.name === 'csrfmiddlewaretoken' || el.name === 'url' || el === personaSelect) return;
            if (initialLimits.get(el) === el.value) return;
            if (Object.hasOwn(ruleSummaries, el.name) && el.value === el.defaultValue) return;
            if (el.name === 'config' || el.name.startsWith('plugin_config__') || el.closest('#id_config_container')) return;
            if (el.type === 'checkbox' || el.type === 'radio') {
                state[el.name + ':' + el.value] = el.checked;
            } else {
                state[el.name] = el.value;
            }
        });
        try {
            localStorage.setItem(STORAGE_KEY, JSON.stringify(state));
        } catch (_) {
            // Storage can be denied without preventing use of the form.
        }
    }

    function loadFormState(fields = {}) {
        const state = getSavedFormState();
        // Older forms saved even untouched limits. Drop only those former
        // defaults on upgrade, keeping custom limits and explicit zeroes.
        if (!state.version) {
            const previous = {max_urls: '10000', crawl_max_size: '100000000000', crawl_timeout: '86400', snapshot_max_size: '3000000000', timeout: '60'};
            for (const [name, value] of Object.entries(previous)) {
                if (state[name] === value) delete state[name];
            }
        }
        personaCookie = getPersonaCookie();
        const options = personaSelect ? [...personaSelect.options] : [];
        preferredPersona = [personaCookie, state.persona].find(name => options.some(option => option.value === name));
        // A validation response already holds the submitted values, including
        // fields the user may have changed after choosing a persona.
        if (form.hasAttribute('data-bound')) {
            showDepthFilters();
            if (moreOptions.querySelector('.errorlist')) moreOptions.open = true;
            return;
        }
        const params = new URLSearchParams(location.search);
        const linkedPersona = params.getAll('persona').at(-1);
        const selectedPersona = linkedPersona === undefined && preferredPersona ? preferredPersona : initialPersona;
        const initial = embeddedPersona(initialPersona);
        const initializedByServer = form.hasAttribute('data-persona-config-lazy');
        // Bulk admin actions carry prefills through the existing import
        // handoff. Protect them from saved state and late persona responses
        // exactly like the native URL-query prefills.
        const prefilled = [...form.elements]
            .filter(el => (params.has(el.name) || Object.hasOwn(fields, el.name)) && el !== personaSelect)
            .map(el => {
                const supplied = Object.hasOwn(fields, el.name);
                return {
                    el,
                    value: supplied && el.type !== 'checkbox' && el.type !== 'radio' ? fields[el.name] : el.value,
                    checked: supplied ? (el.type === 'radio' ? el.value === fields[el.name] : fields[el.name] === true) : el.checked,
                };
            });
        restoringFormState = true;
        for (const [key, value] of Object.entries(state)) {
            const [name, val] = key.split(':');
            if (name === 'url' || name === 'config' || name === 'persona' || name.startsWith('plugin_config__')) continue;
            if (name === 'folder' && params.has(name)) continue;
            const field = `[name="${CSS.escape(name)}"]`;
            const el = form.querySelector(val === undefined ? field : `${field}[value="${CSS.escape(val)}"]`);
            if (!el) continue;
            // The server already resolved these settings from the initial
            // persona. Previously JS overwrote the saved values on each load.
            const configKey = personaFieldKeys[name] || el.closest('[data-plugin-enabled-key]')?.dataset.pluginEnabledKey;
            if (initializedByServer && configKey && Object.hasOwn(initial?.effective_config || {}, configKey)) continue;
            if (val !== undefined) {
                el.checked = Boolean(value);
            } else if (el.type !== 'checkbox' && el.type !== 'radio') {
                if (el.tagName === 'SELECT' && ![...el.options].some(option => option.value === value)) continue;
                el.value = value;
                if (el.type === 'hidden') {
                    el.dispatchEvent(new Event('archivebox:sync-tags', {bubbles: true}));
                    el.dispatchEvent(new Event('change', {bubbles: true}));
                }
            }
        }
        if (!initializedByServer && initial && selectedPersona === initialPersona) applyPersonaConfig(initialPersona, initial);
        // Linked values win on startup. If a saved alternate needs a GET,
        // restore only the fields its response can modify after it settles.
        for (const field of prefilled) restorePrefilledField(field);
        if (prefilled.some(({el}) => el.name.startsWith('url_filters_'))) {
            form.querySelector('[name="url_filters_allowlist"]')?.dispatchEvent(new Event('change', {bubbles: true}));
        }
        restoringFormState = false;
        if (selectedPersona !== initialPersona) {
            selectPersona(selectedPersona, () => {
                for (const field of prefilled) {
                    if (Object.hasOwn(personaFieldKeys, field.el.name)) restorePrefilledField(field);
                }
                finishRestoringFormState();
            });
        } else {
            // A linked choice or a legacy preference may already be rendered
            // by the server. Persist that applied choice without fetching it.
            if (linkedPersona === initialPersona || (linkedPersona === undefined && preferredPersona === initialPersona)) {
                rememberPersona(initialPersona);
            }
            finishRestoringFormState();
        }
    }

    function restorePrefilledField({el, value, checked}) {
        el.value = value;
        if (el === affinity) el.dispatchEvent(new Event('archivebox:load'));
        if (el.type === 'checkbox' || el.type === 'radio') el.checked = checked;
        if (el.type === 'hidden') el.dispatchEvent(new Event('archivebox:sync-tags', {bubbles: true}));
        // Keep the visible quantity controls synchronized with their canonical inputs.
        el.dispatchEvent(new Event('input', {bubbles: true}));
    }

    function finishRestoringFormState() {
        showDepthFilters();
        queueSummaries();
        queueURLPreview();
        applyRequiredSearchPlugin();
        updateChromeToggleButton();
        saveFormState();
    }

    form.addEventListener('change', event => {
        if (event.target !== personaSelect && event.target.matches('input, textarea, select')) saveFormState();
    });

    if (personaSelect) {
        personaSelect.addEventListener('change', function() {
            selectPersona(personaSelect.value);
        });
        form.addEventListener('reset', () => {
            // Delayed responses must not overwrite the browser's reset values.
            personaRequest?.abort();
            personaRequest = null;
            setPersonaPending(false);
            personaStatus.textContent = '';
            queueMicrotask(() => {
                appliedPersona = personaSelect.value;
                updatePersonaButtonHighlights(appliedPersona);
            });
        });
    }

    window.archiveboxAddInput.transfer().then(function(input) {
        loadFormState(input?.fields);
        if (!input) return;
        if (input.files.length) importURLFiles(input.files);
        else {
            urlTextarea.value = input.text;
            dispatchChange(urlTextarea);
            urlTextarea.focus();
        }
    }).catch(function() {
        loadFormState();
        setUploadStatus('Could not open the dropped input. Drop it here again or use Upload.', true);
    });

    // The summaries describe the live form, including restored preferences, bulk
    // actions and persona changes. They never own a second set of saved values.
    const pluginToggles = form.querySelectorAll('.plugin-section-toggle');
    const scheduleSummary = document.getElementById('schedule-summary');
    let summaryFrame;
    function updateSummaries() {
        summaryFrame = null;
        const fields = form.elements;
        const depth = Number(fields.depth.value);
        const filters = [depth ? `${depth} hop${depth === 1 ? '' : 's'}` : 'Just these URLs'];
        if (fields.url_filters_same_domain_only.checked) filters.push('Same domain only');
        if (fields.url_filters_subpaths_only.checked) filters.push('Subpaths only');
        for (const [name, summary] of Object.entries(ruleSummaries)) {
            const input = fields[name];
            const patterns = splitFilterPatterns(input.value);
            const include = name === 'url_filters_allowlist';
            const count = patterns.length;
            if (!count) {
                summary.textContent = include ? 'All URLs' : 'None';
                continue;
            }
            const rules = count === 1 ? 'rule' : 'rules';
            filters.push(include ? `${count} scope ${rules}` : `${count} exclusion${count === 1 ? '' : 's'}`);
            // A domain is useful at a glance. Long generated expressions belong
            // in the Regex tab and must never be rewritten from their summary.
            const domain = patterns.find(pattern => !pattern.startsWith('preset:') && isSimpleFilterPattern(pattern));
            summary.textContent = domain ? domain + (count > 1 ? ` +${count - 1}` : '') : `${count} ${rules}`;
        }
        document.getElementById('filter-summary').textContent = filters.join(' · ');

        // Reuse the units chosen by the quantity widgets, including fractional values.
        const max = Number(maxURLsInput.value);
        const limits = [max ? `${max.toLocaleString()} URL${max === 1 ? '' : 's'}` : 'Unlimited URLs'];
        for (const row of crawlLimits.querySelectorAll('.crawl-limit-field')) {
            const field = row.querySelector('input[name]');
            const amount = row.querySelector('.config-quantity-value, .config-zero-value, .config-concurrency-value') || field;
            const unit = row.querySelector('.config-quantity-unit')?.value;
            const value = amount.value ? Number(amount.value).toLocaleString(undefined, {maximumFractionDigits: 8}) : amount.placeholder;
            row.querySelector('.limit-value').textContent = amount.value && unit ? value + ' ' + unit : value;
            if (!amount.value || !unit) continue;
            if (field === fields.crawl_max_size || field === fields.crawl_timeout) limits.push(amount.value + unit);
            if (field === fields.delete_after) limits.push('Delete after ' + amount.value + unit);
        }
        document.getElementById('limit-summary').textContent = limits.join(' · ');
        document.getElementById('notes-summary').textContent = fields.notes.value;
        const paused = fields.start_paused?.checked;
        const options = [paused && 'Start Paused', fields.notes.value.trim() || 'Notes', scheduleSummary && 'Custom config overrides'];
        document.getElementById('more-summary').textContent = options.filter(Boolean).join(' · ');
        const action = paused ? 'Create Crawl (paused)' : 'Create Crawl and Start Archiving';
        submitButton.title = action;
        submitButton.querySelector('.submit-detail').textContent = depth || paused || fields.schedule?.value.trim() ? action : 'Save pages';
        if (!scheduleSummary) return;
        const selected = Array.from(pluginToggles).filter(toggle => toggle.checked).length;
        document.getElementById('plugin-summary').textContent = selected ? `${selected} selected` : 'Default capture plugins';
        scheduleSummary.textContent = fields.schedule.value.trim() || 'Run once';
    }
    function queueSummaries() {
        // Plugin presets may change dozens of controls in the same frame.
        summaryFrame ??= requestAnimationFrame(updateSummaries);
    }
    form.addEventListener('input', queueSummaries);
    form.addEventListener('change', queueSummaries);
    form.addEventListener('reset', queueSummaries);
    queueSummaries();

    // The browser needs a visible target for validation and links such as /add/#schedule.
    function revealOptions(target) {
        const limit = target?.closest('.crawl-limit-field');
        if (limit) limit.open = true;
        const options = target?.closest('.crawl-options');
        if (options) options.open = true;
        if (moreOptions.contains(target)) moreOptions.open = true;
    }
    form.addEventListener('invalid', event => revealOptions(event.target), true);
    function revealLinkedOptions() {
        revealOptions(document.getElementById(location.hash.slice(1)));
    }
    // A rejected submission can put its first error well below the initial viewport.
    const firstError = form.querySelector('.errorlist');
    if (firstError) {
        revealOptions(firstError);
        firstError.scrollIntoView({block: 'center'});
    }
    else revealLinkedOptions();
    window.addEventListener('hashchange', revealLinkedOptions);

    // Form submission handler
    form.addEventListener('submit', function(event) {
        if (personaRequest || !importOptions.hidden) {
            event.preventDefault();
            return;
        }
        if (pendingFileReads) {
            event.preventDefault();
            setUploadStatus('Please wait for the files to finish reading.', true);
            return;
        }
        document.getElementById('in-progress').style.display = 'block'
        document.getElementById('add-form').style.display = 'none'
        return true
    })
})();
