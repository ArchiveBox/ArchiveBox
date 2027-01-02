(() => {
    // Only discover profiles after an administrator opens the existing
    // Persona's import controls. Closing them cancels any pending import.
    const details = document.querySelector('.persona-extension-setup');
    details?.addEventListener('toggle', async () => {
        const slot = details.querySelector('div');
        if (!details.open) {
            slot.replaceChildren();
            return;
        }
        if (slot.querySelector('.persona-card-import')) return;
        slot.textContent = 'Looking for profiles…';
        try {
            const response = await fetch(details.dataset.url);
            if (!response.ok || response.redirected) throw Error();
            const html = await response.text();
            if (!details.open) return;
            slot.innerHTML = html;
            initialize(slot.querySelector('.persona-card-import'));
            if (details.matches(':target')) details.scrollIntoView({block: 'center'});
        } catch {
            slot.textContent = 'Could not load browser profiles. Reopen to try again.';
        }
    });
    if (details && location.hash === '#' + details.id) details.open = true;
    const panel = document.querySelector('.persona-card-import');
    if (panel) initialize(panel);

    function initialize(panel) {
        const form = panel.closest('form');
        const picker = panel.querySelector('.abx-profile-picker');
        const source = form.elements.import_source;
        const name = form.elements.name;
        const paths = {};
        let previous;

        const updateName = () => {
            for (const label of panel.querySelectorAll('[data-persona-name]')) label.textContent = name.value.trim() || 'your Persona';
        };

        function update() {
            const selected = panel.querySelector('[name=import_mode]:checked');
            if (!selected) return;
            const mode = selected.value;
            // Both sources use the same importer. Keep a pasted endpoint out of
            // the path field when switching back and forth, including after errors.
            if (previous && previous !== mode) {
                paths[previous] = source.value;
                source.value = paths[mode] || '';
            }
            previous = mode;
            source.placeholder = mode === 'cdp' ? 'http://127.0.0.1:9222' : '/…/User Data/Default';
            // Inactive controls must not be validated, copied into FormData by
            // Finish setup or included in a normal Save.
            for (const group of panel.querySelectorAll('[data-mode]')) group.toggleAttribute('hidden', !group.dataset.mode.split(' ').includes(mode));
            for (const input of panel.querySelectorAll('[data-mode] input')) input.disabled = !!input.closest('[hidden]');
            source.required = !source.disabled;
            source.type = mode === 'cdp' ? 'url' : 'text';
            const chosen = mode === 'discovered' && picker.querySelector(':checked')?.closest('label');
            const icon = (chosen || selected.closest('label')).querySelector('img, svg');
            panel.querySelector('[data-source-icon]').replaceChildren(icon.cloneNode(true));
            panel.querySelector('[data-source-label]').textContent = chosen ? chosen.querySelector('b').textContent :
                mode === 'extension' ? 'Your browser' : selected.closest('label').querySelector('[data-mode-label]').textContent;
            panel.querySelector('.persona-import-diagram').hidden = mode === 'none';
        }

        panel.addEventListener('change', update);
        name.addEventListener('input', updateName);
        details?.addEventListener('toggle', () => name.removeEventListener('input', updateName), {once: true});
        for (const button of panel.querySelectorAll('[data-copy]')) {
            button.addEventListener('click', async () => {
                await navigator.clipboard.writeText(button.textContent.trim());
                button.dataset.copied = 'true';
                setTimeout(() => delete button.dataset.copied, 1500);
            });
        }
        updateName();
        update();
    }
})();
