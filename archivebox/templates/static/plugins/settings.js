const settingsGrid = document.querySelector('#crawl_form #plugin-settings');
if (settingsGrid) settingsGrid.dataset.fieldAliases = JSON.stringify({id_max_urls: 'CRAWL_MAX_URLS'});
// Snapshot the submitted values after deferred Add initialization, before
// Machine's DOMContentLoaded handler applies edits from the setup wizard.
document.addEventListener('DOMContentLoaded', () => {
    document.querySelectorAll('.plugin-config-form').forEach(settings => {
        const form = settings.closest('form');
        if (!form) return;
        // Shared settings reveal invalid controls in hidden tabs before saving.
        // Django admin's default novalidate otherwise bypasses that handler.
        form.noValidate = false;
        const value = input => input.multiple ? JSON.stringify([...input.selectedOptions].map(option => option.value)) : input.type === 'checkbox' || input.type === 'radio' ? input.checked : input.value;
        const inputs = [...settings.querySelectorAll('.plugin-config-input[name][data-config-key]')];
        const original = new Map(inputs.map(input => [input, value(input)]));
        const pending = [...form.querySelectorAll('[name="settings_changed"]')].map(input => input.value);
        const changed = input => value(input) !== original.get(input);
        const toolbar = form.id === 'persona_form' && document.querySelector('.admin-toolbar:has(.ab-settings-save-top)');
        if (toolbar) {
            // The key-value editor populates its hidden JSON value during document
            // initialization. Read it at window bubbling time, after those handlers.
            window.addEventListener('DOMContentLoaded', () => {
                const fields = [...form.elements].filter(input => input.name && !input.disabled && !settings.contains(input));
                fields.forEach(input => original.set(input, value(input)));
                const rejected = pending.length > 0 || Boolean(form.querySelector('.errornote'));
                let frame;
                function updateToolbar() {
                    // Sidebar switches and quantity widgets also update their backing
                    // inputs. Compare the final values once, including edits undone.
                    cancelAnimationFrame(frame);
                    frame = requestAnimationFrame(() => {
                        toolbar.classList.toggle('is-dirty', rejected || fields.some(changed) || inputs.some(changed));
                    });
                }
                form.addEventListener('input', updateToolbar);
                form.addEventListener('change', updateToolbar);
                form.addEventListener('reset', updateToolbar);
                form.addEventListener('click', event => {
                    if (event.target.closest('[data-remove-config-row]')) updateToolbar();
                });
                // Actions wrap into multiple rows on narrow screens.
                new ResizeObserver(() => {
                    document.documentElement.style.setProperty('--toolbar-height', toolbar.offsetHeight + 'px');
                }).observe(toolbar);
                updateToolbar();
            }, {once: true});
        }
        const marker = document.createElement('input');
        marker.type = 'hidden'; marker.name = 'settings_editor'; marker.value = '1'; form.append(marker);
        const mark = event => event.target.closest('.plugin-config-field')?.classList.add('settings-edited');
        settings.addEventListener('input', mark);
        settings.addEventListener('change', mark);
        form.addEventListener('submit', () => {
            form.querySelectorAll('[name="settings_changed"]').forEach(input => input.remove());
            const changedKeys = new Set([...pending, ...inputs.filter(changed).map(input => input.dataset.configKey)]);
            changedKeys.forEach(key => {
                const input = document.createElement('input');
                input.type = 'hidden'; input.name = 'settings_changed'; input.value = key; form.append(input);
            });
        });
        // A toolbar can be clicked while the browser is still parsing the form.
        // Enable submission only after widgets and change tracking are ready.
        document.querySelectorAll('[data-settings-submit]').forEach(control => {
            if (control.form === form) control.disabled = false;
        });
    });
}, {capture: true});


(() => {
    if (window.archiveboxPluginPreviewsInstalled) return;
    window.archiveboxPluginPreviewsInstalled = true;
    const initialize = () => {
        const observer = new IntersectionObserver(entries => entries.forEach(entry => {
            if (!entry.isIntersecting) return;
            observer.unobserve(entry.target);
            const image = entry.target.querySelector('[data-plugin-preview-src]');
            if (!image) return;
            const link = image.closest('.config-plugin-preview');
            image.addEventListener('load', () => { link.hidden = false; }, {once: true});
            image.addEventListener('error', () => { link.remove(); }, {once: true});
            image.src = image.dataset.pluginPreviewSrc;
        }));
        document.querySelectorAll('[data-plugin-preview-src]').forEach(image => {
            const card = image.closest('.plugin-card');
            if (card) observer.observe(card);
        });
    };
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', initialize, {once: true}); else initialize();
})();
