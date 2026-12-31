(() => {
  // Touch scrolling must never turn into a move, including native link/image
  // drags in read-only sidebars and rows added by streamed searches.
  const mobileDragViewport = matchMedia('(max-width: 767px)');
  document.addEventListener('dragstart', event => {
    if (mobileDragViewport.matches && event.target.closest?.('.snapshot-library')) {
      event.preventDefault();
      event.stopImmediatePropagation();
    }
  }, true);
  const {initializeTags, bindCompactTags} = window.djangoTagLayout('.column-title_str');

  // Paint ranges without modifying links or the tag editor's text nodes. A
  // single URL can span several elements (scheme, host, path and query).
  let highlightedQuery, pattern;
  function highlightRows(added) {
    if (!CSS.highlights) return;
    const query = new URLSearchParams(location.search).get('q') || '';
    if (query !== highlightedQuery) {
      highlightedQuery = query;
      added = null;
      const terms = new Set();
      // Highlight literal operands only. Keep quoted phrases together and
      // leave operator names, negations and source restrictions out.
      for (const [raw] of query.matchAll(/(?:[^\s()"\\]|\\.|"(?:[^"\\]|\\.)*")+/gu)) {
        if (/^(?:AND|OR|NOT)$|^~/.test(raw)) continue;
        const value = raw.replace(/^(?:url|domain|site|tags?|title|word|literal|meta|deep|search|contents):/i, '');
        if (value === raw && /^[\w.]+:(?!\/\/)/.test(raw)) continue;
        const parts = /^tags?:/i.test(raw) ? value.match(/"(?:[^"\\]|\\.)*"|[^,"]+/gu) : [value];
        for (const part of parts || []) {
          const term = part.replace(/^"|"$/g, '').replace(/\\(.)/gu, '$1');
          if (term) terms.add(term.replace(/[.*+?^$\\{}()|[\]]/g, '\\$&'));
        }
      }
      pattern = terms.size ? new RegExp([...terms].sort((a, b) => b.length - a.length).join('|'), 'giu') : null;
    }
    if (!added) CSS.highlights.delete('snapshot-search');
    if (!pattern) return;
    const marks = CSS.highlights.get('snapshot-search') || new Highlight();
    const rows = added || document.querySelectorAll('#result_list tbody tr, .cards > .card');
    for (const row of rows) {
      for (const field of row.querySelectorAll('.field-title_str > a b, .snapshot-original-url code, .external-description, .tag-link, .card-title .title-text, .card-url code')) {
        const walker = document.createTreeWalker(field, NodeFilter.SHOW_TEXT);
        let offset = 0, node = walker.nextNode();
        for (const match of field.textContent.matchAll(pattern)) {
          const range = new Range();
          for (const at of [match.index, match.index + match[0].length]) {
            while (node && offset + node.length < at) {
              offset += node.length;
              node = walker.nextNode();
            }
            if (at === match.index) range.setStart(node, at - offset);
            else range.setEnd(node, at - offset);
          }
          marks.add(range);
        }
      }
    }
    CSS.highlights.set('snapshot-search', marks);
  }
  document.addEventListener('DOMContentLoaded', () => highlightRows(), {once: true});

  let finishInitialRows;
  function startSnapshotRows(boundary) {
    const form = boundary.closest('form');
    const last = boundary.previousElementSibling;
    // With filters open their sidebar below the table also participates in layout.
    if (!form || !last || !document.body.classList.contains('filters-collapsed')) return;
    // Tables provide a template of width probes. Fixed-width grid cards
    // can bind their counters immediately without probing the later cards.
    const probes = boundary.content ? [...boundary.content.children] : [];
    if (probes.length) boundary.before(boundary.content);
    try {
      initializeTags(form);
    } finally {
      probes.forEach(probe => probe.remove());
    }
    // The column widths already account for the remaining rows. Even on a
    // tall screen these rows can paint while the rest of the page arrives.
    // Page-wide selection needs all rows and Django's DOM-ready handlers.
    const bulk = form.querySelectorAll('.actions, #action-toggle');
    bulk.forEach(control => { control.inert = true; });
    document.addEventListener('DOMContentLoaded', () => {
      bulk.forEach(control => { control.inert = false; });
    }, {once: true});
    const ready = document.createElement('span');
    ready.className = 'snapshot-library-ready';
    ready.hidden = true;
    form.closest('.snapshot-library').append(ready);
    // The rest of the table can arrive after the new document is visible.
    document.querySelector('link[rel="expect"][href="#snapshot-library-ready"]')?.remove();
    finishInitialRows = () => {
      const added = [];
      for (let row = last.nextElementSibling; row; row = row.nextElementSibling) {
        if (row.matches('[data-snapshot-id]')) added.push(row);
      }
      // Finish the complete native table before the parser reveals its footer.
      initializeTags(form, added, true);
    };
  }

  // The async preview loader may arrive after a second sidebar click. Observe
  // native navigations here, before the first link can receive input.
  let departure;
  window.navigation?.addEventListener('navigate', event => {
    if (event.destination.sameDocument || event.downloadRequest != null) return;
    const target = new URL(event.destination.url);
    if (target.origin === location.origin && target.pathname === location.pathname) departure = event.signal;
  });
  window.addEventListener('pageshow', event => {
    if (event.persisted) departure = null;
  });

  function liveRows() {
    return [...document.querySelectorAll('[data-live-snapshot]')].slice(0, 20).map(tile => tile.dataset.liveSnapshot + ':' + (tile.dataset.saved || ''));
  }
  function updateRows(rows) {
    for (const [id, [status, bar, title, src, files, count, kind]] of Object.entries(rows)) {
      const tile = document.querySelector(`[data-live-snapshot="${id}"]`);
      if (!tile) continue;
      const row = tile.closest('[data-snapshot-id]');
      const cell = row.querySelector('.field-status_with_progress, .card-status');
      // Only these two fragments come from our existing server renderers.
      // A captured title is always text, never HTML.
      if (!['started', 'queued'].includes(status)) delete tile.dataset.liveSnapshot;
      if (status === 'sealed' && cell?.matches('.card-status')) cell.remove();
      else if (cell && cell.innerHTML !== bar) cell.innerHTML = bar;
      const heading = row.querySelector('.title-text, .field-title_str > a b');
      if (title && heading && heading.textContent !== title) heading.textContent = title;
      const icons = row.querySelector('.field-files');
      if (icons && files != null) {
        const n = parseInt(count, 10);
        icons.innerHTML = files;
        const size = row.querySelector('.field-size_with_stats small');
        if (size) {
          size.title = n + ' successful outputs';
          size.textContent = n + (n === 1 ? ' result' : ' results');
        }
      }
      tile.dataset.saved = count;
      if (src && kind === 'card') {
        tile.preview = null;
        tile.innerHTML = src;
        tile.firstElementChild.inert = true;
      } else if (src && !tile.querySelector('template[data-admin-preview], .screenshot-thumbnail')) {
        const image = new Image();
        // Keep small icons at native size and social previews uncropped.
        image.style.cssText = kind === 'primary_preview' ?
          'width:100%;height:100%;object-fit:cover;object-position:top' :
          'max-width:100%;max-height:100%;object-fit:scale-down';
        image.onload = () => { if (tile.preview === image) tile.replaceChildren(image); };
        tile.preview = image;
        image.src = src;
      }
    }
  }
  // The shared layout script loads in the head, before either table exists.
  // Public pages have no admin monitor and a search may reveal new live rows.
  let polling = false;
  async function refresh() {
    const ids = liveRows();
    polling = !!ids.length;
    if (!polling) return;
    if (!document.hidden) updateRows(await (await fetch('/progress.json?rows=' + ids)).json());
    setTimeout(refresh, performance.now() < 4500 ? 1000 : 5000);
  }
  document.addEventListener('DOMContentLoaded', () => {
    const rows = document.querySelector('.public-snapshot-list #result_list tbody');
    if (!rows) return;
    new MutationObserver(() => { if (!polling) refresh(); }).observe(rows, {childList: true});
    refresh();
  }, {once: true});
  window.archiveboxLibraryLayout = {
    liveRows, updateRows, highlightRows,
    get leaving() { return departure && !departure.aborted; },
    initializeTags,
    startSnapshotRows,
    finishSnapshotRows() {
      finishInitialRows?.();
      finishInitialRows = undefined;
    },
    bindCompactTags,
  };
})();
