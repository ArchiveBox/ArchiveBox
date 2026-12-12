/* Load saved screenshots after the list has painted, including offscreen rows. */
(function observeSnapshotPreviews() {
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', observeSnapshotPreviews, {once: true});
        return;
    }

    const selector = 'template[data-admin-preview]';
    const pending = new Set();
    const ready = new Set();
    const loading = new Map();
    const maxLoading = 6;
    let scheduled = false;

    function load(template) {
        // A pending image does not need to invalidate the laid-out table.
        const image = document.importNode(template.content.firstElementChild, true);
        const fallbacks = image.dataset.fallbacks?.split('\n') || [];
        loading.set(template, image);

        image.addEventListener('load', () => {
            if (loading.get(template) !== image) return;
            if (template.isConnected) {
                const initial = template.parentElement?.querySelector('.snapshot-thumbnail-initial');
                if (initial) initial.hidden = true;
                image.hidden = false;
                template.replaceWith(image);
            }
            loading.delete(template);
            fillSlots();
        }, {once: true});
        image.addEventListener('error', () => {
            if (loading.get(template) !== image) return;
            const next = fallbacks.shift();
            if (next) {
                image.src = next;
                return;
            }
            template.remove();
            loading.delete(template);
            fillSlots();
        });
    }

    function fillSlots() {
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
    }).observe(document.body, {childList: true, subtree: true});
})();
