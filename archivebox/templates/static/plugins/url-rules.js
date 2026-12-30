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
        const editor = widget.closest('form').querySelector('#id_config_rows').closest('.key-value-editor');
        for (const field of widget.querySelectorAll('[data-config-key]')) {
            const sync = () => editor.setConfigRow(field.dataset.configKey, field.value.trim());
            field.addEventListener('input', sync);
            field.addEventListener('change', sync);
            // The editor installs its hooks in a separate deferred script.
            document.addEventListener('DOMContentLoaded', sync, { once: true });
        }
    }
})();
