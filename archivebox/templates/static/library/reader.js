(() => {
    const root = document.querySelector('.reading');
    const notes = root.querySelector('#notes');
    const article = root.querySelector('#article');
    const key = 'archivebox.reader.' + root.dataset.user + '.';
    function read(name) {
        try { return localStorage.getItem(key + name); } catch { return null; }
    }
    function remember(name, value) {
        try { localStorage.setItem(key + name, value); } catch { /* Storage is optional. */ }
    }
    for (const card of root.querySelectorAll('.review-grid article')) {
        const progress = Number(read(card.dataset.snapshot));
        if (progress) card.querySelector('footer span').prepend(Math.round(progress * 100) + '% · ');
    }
    root.querySelector('#download-notes')?.addEventListener('click', () => {
        const markdown = Array.from(root.querySelectorAll('article'), card => {
            const title = card.querySelector('h1, h2').textContent;
            const url = card.querySelector('.reading-source').textContent;
            const body = notes?.value ?? card.querySelector('.review-notes')?.textContent ?? '';
            return '# ' + title + '\n\n' + url + '\n\n' + body + '\n';
        }).join('\n---\n\n');
        const link = document.createElement('a');
        link.href = URL.createObjectURL(new Blob([markdown], {type: 'text/markdown;charset=utf-8'}));
        link.download = notes ? root.querySelector('[data-snapshot]').dataset.snapshot + '.md' : 'ArchiveBox.md';
        link.click();
        setTimeout(() => URL.revokeObjectURL(link.href), 1000);
    });
    const colors = root.querySelector('.review-colors');
    if (colors) {
        // Compare only the thumbnails already loaded for this page. Reading
        // full captures here would make a simple sort trigger remote file I/O.
        const grid = root.querySelector('.review-grid');
        const cards = Array.from(grid.children);
        const palettes = new Map();
        const canvas = document.createElement('canvas');
        canvas.width = canvas.height = 48;
        const context = canvas.getContext('2d', {willReadFrequently: true});
        const reset = colors.querySelector('button');
        const picker = colors.querySelector('input');
        function sortBy(score) {
            const scores = new Map(Array.from(palettes, ([card, bins]) => [card, score(bins)]));
            grid.append(...cards.slice().sort((a, b) => (scores.get(b) ?? -1) - (scores.get(a) ?? -1)));
            reset.disabled = false;
        }
        reset.onclick = () => {
            grid.append(...cards);
            reset.disabled = true;
        };
        picker.oninput = () => {
            const [r, g, b] = picker.value.slice(1).match(/../g).map(n => parseInt(n, 16));
            sortBy(bins => {
                let score = 0;
                for (const [bin, count] of bins) {
                    const distance = Math.hypot(r - ((bin >> 6) * 32 + 16), g - (((bin >> 3) & 7) * 32 + 16), b - ((bin & 7) * 32 + 16));
                    score += count * Math.exp(-distance / 32);
                }
                return score;
            });
        };
        function sample(image) {
            const card = image.closest('article');
            if (!card || palettes.has(card)) return;
            context.drawImage(image, 0, 0, 48, 48);
            const pixels = context.getImageData(0, 0, 48, 48).data;
            const bins = new Map();
            // Quantize RGB so JPEG compression and antialiasing don't turn
            // nearly identical colors into different matches.
            for (let i = 0; i < pixels.length; i += 4) {
                const bin = (pixels[i] >> 5) * 64 + (pixels[i + 1] >> 5) * 8 + (pixels[i + 2] >> 5);
                bins.set(bin, (bins.get(bin) || 0) + 1);
            }
            palettes.set(card, bins);
            const button = card.querySelector('footer button');
            button.onclick = () => {
                sortBy(other => {
                    let overlap = 0;
                    for (const [bin, count] of bins) overlap += Math.min(count, other.get(bin) || 0);
                    return overlap;
                });
                colors.scrollIntoView({block: 'start'});
            };
            if (palettes.size >= 2) {
                colors.hidden = false;
                for (const item of palettes.keys()) item.querySelector('footer button').hidden = false;
            }
        }
        // The shared preview loader swaps in the decoded image after load.
        const observe = () => grid.querySelectorAll('img.screenshot-thumbnail').forEach(sample);
        new MutationObserver(observe).observe(grid, {childList: true, subtree: true});
        observe();
    }
    if (!notes) return;

    const source = root.querySelector('#reading-source');
    if (source) source.onchange = () => {
        const url = new URL(location.href);
        url.searchParams.set('source', source.value);
        url.hash = '';
        location.assign(url);
    };
    const form = notes.form;
    const status = form.querySelector('output');
    const save = form.querySelector('button[type=submit]');
    const highlight = root.querySelector('#highlight');
    let original = notes.value;
    async function post(values) {
        const data = new URLSearchParams(values);
        data.set('csrfmiddlewaretoken', form.elements.csrfmiddlewaretoken.value);
        const response = await fetch(location.pathname, {method: 'POST', body: data});
        if (response.status === 409) throw new Error((await response.json()).error);
        if (!response.ok || response.redirected) throw new Error('Save failed. Check your connection and sign-in.');
        return response.json();
    }
    for (const button of root.querySelectorAll('[data-tag]')) {
        button.onclick = async () => {
            button.disabled = true;
            try {
                const result = await post({tag: button.dataset.tag, enabled: button.ariaPressed === 'true' ? '0' : '1'});
                button.ariaPressed = String(result.enabled);
            } catch (error) {
                status.textContent = error.message;
            } finally {
                button.disabled = false;
            }
        };
    }

    // Keep the article a single, immutable text node. Ranges can cross
    // paragraphs and overlap without changing offsets or replay files.
    function passages() {
        if (!article) return;
        const list = form.querySelector('#passages');
        list.replaceChildren();
        const ranges = [];
        for (const match of notes.value.matchAll(/^> .*(?:\n> .*)*/gm)) {
            const quote = match[0].replace(/^> /gm, '');
            const start = article.textContent.indexOf(quote);
            if (!quote || start < 0) continue;
            const range = document.createRange();
            range.setStart(article.firstChild, start);
            range.setEnd(article.firstChild, start + quote.length);
            ranges.push(range);
            const button = document.createElement('button');
            button.type = 'button';
            button.textContent = quote.length > 145 ? quote.slice(0, 145) + '…' : quote;
            button.onclick = () => {
                window.scrollBy({top: range.getBoundingClientRect().top - innerHeight / 3, behavior: 'instant'});
                if (!CSS.highlights) {
                    getSelection().removeAllRanges();
                    getSelection().addRange(range);
                }
            };
            list.append(button);
        }
        if (CSS.highlights) CSS.highlights.set('passages', new Highlight(...ranges));
    }
    passages();
    notes.oninput = () => {
        status.textContent = notes.value === original ? '' : 'Unsaved changes';
        passages();
    };
    window.addEventListener('beforeunload', event => {
        if (notes.value !== original) event.preventDefault();
    });
    form.onsubmit = async event => {
        event.preventDefault();
        if (!save || save.disabled) return;
        save.disabled = true;
        const submitted = notes.value;
        try {
            const result = await post({notes: submitted, original});
            original = result.notes;
            if (notes.value === submitted) notes.value = original;
            status.textContent = notes.value === original ? 'Saved' : 'Unsaved changes';
            passages();
        } catch (error) {
            status.textContent = error.message;
        } finally {
            save.disabled = false;
        }
    };
    if (highlight) {
        let selected = '';
        document.addEventListener('selectionchange', () => {
            const selection = getSelection();
            selected = article.contains(selection.anchorNode) && article.contains(selection.focusNode) ? selection.toString().trim() : '';
            highlight.disabled = !selected || save.disabled;
        });
        highlight.onmousedown = event => event.preventDefault();
        highlight.onclick = () => {
            if (!selected || save.disabled) return;
            const quote = selected.replace(/^/gm, '> ');
            notes.value = (notes.value ? notes.value.trimEnd() + '\n\n' : '') + quote + '\n\n';
            getSelection().removeAllRanges();
            notes.scrollTop = notes.scrollHeight;
            passages();
            form.requestSubmit();
        };
    }
    const theme = root.querySelector('#theme');
    theme.ariaPressed = String(root.classList.toggle('dark', read('dark') === 'true'));
    theme.onclick = () => {
        theme.ariaPressed = String(root.classList.toggle('dark'));
        remember('dark', theme.ariaPressed);
    };
    if (!article) return;
    const focus = root.querySelector('#focus-reader');
    focus.onclick = () => { focus.ariaPressed = String(root.classList.toggle('focus')); };
    root.querySelector('#notes-link').onclick = () => {
        if (root.classList.contains('focus')) focus.click();
        notes.focus();
    };
    let size = Number(read('size')) || 19;
    function resize(delta) {
        size = Math.min(34, Math.max(14, size + delta));
        article.style.setProperty('--size', size + 'px');
        remember('size', size);
    }
    root.querySelector('#larger').onclick = () => resize(1);
    root.querySelector('#smaller').onclick = () => resize(-1);
    resize(0);

    // Store only fractions, scoped to this browser and account. A new font
    // size or device width changes the distance to the end of the article.
    const id = root.querySelector('[data-snapshot]').dataset.snapshot;
    function distance() { return Math.max(1, article.getBoundingClientRect().bottom + scrollY - innerHeight + 30); }
    if (!location.hash && !scrollY && Number(read(id))) window.scrollTo(0, Number(read(id)) * distance());
    window.addEventListener('pagehide', () => {
        remember(id, Math.min(1, Math.max(0, scrollY / distance())));
    });

    const listen = root.querySelector('#listen');
    if ('speechSynthesis' in window) {
        // Only offer installed voices so private captures stay on the device.
        const voice = () => speechSynthesis.getVoices().find(v => v.localService && v.lang.startsWith(document.documentElement.lang.split('-')[0]));
        const voicesChanged = () => { listen.hidden = !voice(); };
        voicesChanged();
        speechSynthesis.addEventListener('voiceschanged', voicesChanged);
        function stop() {
            listen.textContent = 'Listen';
            speechSynthesis.cancel();
        }
        listen.onclick = () => {
            if (listen.textContent === 'Stop') return stop();
            const chunks = article.textContent.match(/.{1,200}(?:\s|$)|.{1,200}/g);
            let index = 0;
            const next = () => {
                if (listen.textContent !== 'Stop' || index >= chunks.length || !voice()) return stop();
                const speech = new SpeechSynthesisUtterance(chunks[index++]);
                speech.voice = voice();
                speech.onend = next;
                speech.onerror = stop;
                speechSynthesis.speak(speech);
            };
            listen.textContent = 'Stop';
            next();
        };
        window.addEventListener('pagehide', stop);
    }
})();
