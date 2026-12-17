/* Load saved screenshots after the list has painted, including offscreen rows. */
(function observeSnapshotPreviews() {
    const selector = 'template[data-admin-preview]';
    const pending = new Set();
    const ready = new Set();
    const loading = new Map();
    const maxLoading = 6;
    let scheduled = false;

    function load(template) {
        // A pending image does not need to invalidate the laid-out table.
        const preview = template.content.firstElementChild;
        const image = document.importNode(preview, true);
        const fallbacks = image.dataset.fallbacks?.split('\n') || [];
        loading.set(template, image);

        image.addEventListener('load', () => {
            if (loading.get(template) !== image) return;
            if (template.isConnected) {
                // Changing [hidden] on a live initial invalidates ancestor :has()
                // selectors across the entire library on every screenshot load.
                // The admin preview owns this fixed-size box. Keep its fallback
                // until success, then swap both the letter and template at once.
                image.hidden = false;
                template.parentElement.replaceChildren(image);
            }
            loading.delete(template);
            fillSlots();
        }, {once: true});
        image.addEventListener('error', () => {
            if (loading.get(template) !== image) return;
            const next = fallbacks.shift();
            if (next && !window.archiveboxLibraryLayout?.leaving) {
                // Keep a visible row's slot ahead of offscreen previews.
                image.src = next;
                return;
            }
            if (next) {
                // A failure can arrive after a click. Queue the fallback
                // without fetching it unless the user stays on this page.
                preview.setAttribute('src', next);
                preview.dataset.fallbacks = fallbacks.join('\n');
                ready.add(template);
            } else {
                template.remove();
            }
            loading.delete(template);
            fillSlots();
        });
    }

    // Keep the current images in place, but leave the connections free for
    // the next document. Resume on cancellation or return from the back cache.
    window.navigation?.addEventListener('navigateerror', fillSlots);
    window.addEventListener('pageshow', fillSlots);
    function fillSlots() {
        if (window.archiveboxLibraryLayout?.leaving) return;
        for (const template of ready) {
            if (loading.size >= maxLoading) break;
            ready.delete(template);
            if (template.isConnected) load(template);
        }
    }

    function schedule() {
        if (scheduled || !pending.size) return;
        scheduled = true;
        // Only new rows need a paint. Leaving a slot empty for two more frames
        // after every image load slows down screenshots below the fold.
        requestAnimationFrame(() => requestAnimationFrame(() => {
            scheduled = false;
            for (const template of pending) ready.add(template);
            pending.clear();
            fillSlots();
        }));
    }

    function visitTemplates(node, visit) {
        if (node.nodeType !== Node.ELEMENT_NODE) return;
        if (node.matches(selector)) visit(node);
        node.querySelectorAll(selector).forEach(visit);
    }

    visitTemplates(document.documentElement, template => pending.add(template));
    schedule();
    // A search or folder change can detach a still-loading image without
    // firing load or error. Free its slot for the replacement rows.
    new MutationObserver(records => {
        records.forEach(record => {
            record.removedNodes.forEach(node => visitTemplates(node, template => {
                pending.delete(template);
                ready.delete(template);
            }));
            record.addedNodes.forEach(node => visitTemplates(node, template => pending.add(template)));
        });
        for (const [template, image] of loading) {
            if (!template.isConnected) {
                loading.delete(template);
                image.removeAttribute('src');
            }
        }
        fillSlots();
        schedule();
    }).observe(document.documentElement, {childList: true, subtree: true});
})();
