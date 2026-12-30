(() => {
    for (const panel of document.querySelectorAll('.config-rule-presets')) {
        const widget = panel.closest('.config-url-rules');
        const form = widget.closest('form');
        const link = widget.querySelector('.config-rule-defaults a');
        const persona = form?.querySelector('[name="persona"]');
        if (link) {
            const base = link.href;
            const updateLink = () => {
                const url = new URL(base);
                if (form?.id === 'persona_form' && document.body.classList.contains('change-form')) {
                    url.pathname = location.pathname;
                    url.hash = 'id_plugin_config__archivebox__DISCOVERED_URL_DENYLIST';
                } else if (persona?.value) {
                    url.searchParams.set('persona', form.id === 'add-form' ? persona.value : persona.selectedOptions[0].textContent.trim());
                }
                link.href = url.href;
            };
            updateLink();
            persona?.addEventListener('change', updateLink);
            link.addEventListener('click', updateLink);
        }
        panel.examples = {
            login: '/login, /logout, /signin',
            passwords: '/password, /signup, /register',
            checkout: '/checkout, /cart, /orders',
        };
    }

    document.addEventListener('url-rules-preview', event => {
        const widget = event.target;
        const form = widget.closest('form');
        const raw = widget.querySelector('.config-rule-raw');
        const payload = event.detail;
        if (raw.dataset.configKey === 'DISCOVERED_URL_DENYLIST') payload.discovered_denylist = raw.value;
        payload.default_denylist = form?.querySelector('.plugin-config-input[data-config-key="DEFAULT_URL_DENYLIST"]')?.value ?? form?.dataset.defaultDenylist ?? widget.dataset.defaultDenylist;
    });

    // Add submits its multiline fields directly. Only the admin config editor
    // needs the submitted and displayed rules kept in sync.
    for (const widget of document.querySelectorAll('form:not(#add-form):has(#id_config_rows) .url-filters-widget')) {
        const allowlistField = widget.querySelector('[data-config-key="URL_ALLOWLIST"]');
        const denylistField = widget.querySelector('[data-config-key="URL_DENYLIST"]');
        function getConfigEditorRows() {
            return document.getElementById('id_config_rows');
        }

        function getConfigUpdater() {
            return window.updateHiddenField_id_config || null;
        }

        function findConfigRow(key) {
            var rows = getConfigEditorRows();
            if (!rows) {
                return null;
            }
            var matches = Array.prototype.filter.call(rows.querySelectorAll('.key-value-row'), function(row) {
                var keyInput = row.querySelector('.kv-key');
                return keyInput && keyInput.value.trim() === key;
            });
            return matches.length ? matches[0] : null;
        }

        function addConfigRow() {
            if (typeof window.addKeyValueRow_id_config === 'function') {
                window.addKeyValueRow_id_config();
                var rows = getConfigEditorRows();
                return rows ? rows.lastElementChild : null;
            }
            return null;
        }

        function setConfigRow(key, value) {
            var rows = getConfigEditorRows();
            var updater = getConfigUpdater();
            if (!rows || !updater) {
                return;
            }

            var row = findConfigRow(key);
            if (!value) {
                // Initial sync must preserve an explicitly empty frozen
                // rule. Remove a row only when clearing an existing value.
                if (row && row.querySelector('.kv-value').value) {
                    row.remove();
                    updater();
                }
                return;
            }

            if (!row) {
                row = addConfigRow();
            }
            if (!row) {
                return;
            }

            var keyInput = row.querySelector('.kv-key');
            var valueInput = row.querySelector('.kv-value');
            if (!keyInput || !valueInput) {
                return;
            }

            // Typing a URL often leaves both rules unchanged. Re-emitting their
            // inputs would rebuild the preview and the advanced config editor.
            if (keyInput.value === key && valueInput.value === value) return;
            keyInput.value = key;
            valueInput.value = value;
            keyInput.dispatchEvent(new Event('input', { bubbles: true }));
            valueInput.dispatchEvent(new Event('input', { bubbles: true }));
            updater();
        }

        function syncConfigEditor() {
            setConfigRow('URL_ALLOWLIST', allowlistField.value.trim());
            setConfigRow('URL_DENYLIST', denylistField ? denylistField.value.trim() : '');
        }

        allowlistField.addEventListener('input', syncConfigEditor);
        allowlistField.addEventListener('change', syncConfigEditor);
        if (denylistField) {
            denylistField.addEventListener('input', syncConfigEditor);
            denylistField.addEventListener('change', syncConfigEditor);
        }

        // The key-value editor installs its hooks in a separate deferred script.
        document.addEventListener('DOMContentLoaded', syncConfigEditor, { once: true });
    }
})();
