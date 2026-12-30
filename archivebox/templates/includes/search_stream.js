let activeSearch = null;
let searchTimer;
let interrupted = false;

function stopSearchTimer() {
    clearInterval(searchTimer);
    searchTimer = null;
}

function watchSearchInput(streamSearch) {
    // The operator editor emits input on q for committed edits, including
    // paste, undo, and suggestions. Ignore its provisional composition text.
    document.addEventListener('input', ({target}) => {
        const form = target.form;
        if (form?.id !== 'changelist-search' || target.name !== 'q') return;
        // A manual response can replace the editor. Automatic results keep it
        // attached, so let those arrive until the next query supersedes them.
        if (activeSearch && !activeSearch.automatic) {
            interrupted = true;
            activeSearch.abort();
            clearSearchLoading(activeSearch);
        }
        if (searchTimer) return;
        // Read the latest text on a fixed cadence, even during continuous
        // typing. The first tick without a change stops the interval.
        searchTimer = setInterval(() => {
            if (!form.isConnected) return stopSearchTimer();
            const params = new URL(location.href).searchParams;
            const query = target.value.trim();
            if (!interrupted && query === (params.get('q') || '') &&
                (form.elements.search_mode?.value || 'query') === (params.get('search_mode') || 'query')) return stopSearchTimer();
            if (query) streamSearch(form, true);
            // Clearing a search uses the list's normal, filter-preserving GET.
            else if (params.get('q')) form.requestSubmit();
            else stopSearchTimer();
        }, 1500);
    });
    document.addEventListener('compositionstart', ({target}) => {
        if (target.closest('#changelist-search')) stopSearchTimer();
    });
}

function startSearch(eventOrForm, automatic) {
    const submitted = eventOrForm instanceof Event;
    const form = submitted ? eventOrForm.target : eventOrForm;
    if (form?.id !== 'changelist-search') return;
    if (submitted) stopSearchTimer();
    const query = form.elements.q.value.trim();
    if (!query && (automatic || submitted || !new URL(location.href).searchParams.has('external'))) return;

    if (submitted) eventOrForm.preventDefault();
    const listUrl = new URL(location.href);
    listUrl.searchParams.set('q', query);
    listUrl.searchParams.set('search_mode', form.elements.search_mode?.value || 'query');
    if (automatic || submitted) {
        // A new search replaces the results, including the target of any
        // in-page link. Keep the fragment on an initial page load.
        listUrl.hash = '';
        listUrl.searchParams.delete('external');
        if (typeof externalProviders !== 'undefined') {
            const tokens = query.toLowerCase().match(/(?:[^\s"]|"(?:[^"\\]|\\.)*")+/g) || [];
            for (const [name, operator] of Object.entries(externalProviders)) {
                if (!operator || !tokens.some(token => token.startsWith(operator + ':'))) continue;
                // Never send a partially typed query to an external service.
                if (automatic) return stopSearchTimer();
                listUrl.searchParams.set('external', name);
                break;
            }
        }
        listUrl.searchParams.delete('p');
        listUrl.searchParams.delete('page');
    }

    // Enter always supersedes an automatic stream, even for the same text.
    // A duplicate submission during initial page load can reuse its stream.
    if (activeSearch && !activeSearch.automatic && !activeSearch.signal.aborted && activeSearch.listUrl === listUrl.href) return;
    activeSearch?.abort();
    const controller = new AbortController();
    controller.automatic = automatic;
    controller.listUrl = listUrl.href;
    // Disconnect speculative work promptly. Explicit submissions keep the
    // normal provider deadlines, including long-running content searches.
    if (automatic) {
        controller.timeout = setTimeout(() => {
            controller.timedOut = true;
            controller.abort();
        }, 8000);
    }
    interrupted = false;
    activeSearch = controller;
    return {controller, listUrl};
}

function finishSearch(controller, failed) {
    clearTimeout(controller.timeout);
    controller.progress.stop();
    if (activeSearch !== controller) return;
    if (!failed) clearSearchLoading(controller);
    if (controller.timedOut) {
        interrupted = true;
        const status = document.querySelector('.search-empty-state p')
            || document.querySelector('.archivebox-search-stream-status');
        if (status) {
            status.textContent = 'Search timed out. Press Enter to retry.';
            status.hidden = false;
        }
    }
    activeSearch = null;
}
