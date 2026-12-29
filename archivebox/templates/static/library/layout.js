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
  function setBadgeCounter(row, total, visible) {
    const expanded = row.pills.classList.contains('library-tags-expanded');
    const label = row.pills.dataset.badgeLabel || 'tags';
    row.toggle.hidden = expanded ? total === 0 : total <= visible;
    const text = expanded ? `Show fewer ${label}` : `+${total - visible}`;
    if (row.toggle.textContent !== text) row.toggle.textContent = text;
    row.toggle.setAttribute('aria-label', expanded ? `Show fewer ${label}` : `Show all ${total} ${label}`);
    row.toggle.setAttribute('aria-expanded', String(expanded));
  }
  function updateCompactBadges(row) {
    const pills = row.pills.querySelectorAll('.tag-pill');
    if (pills.length <= 2) row.pills.classList.remove('library-tags-expanded');
    pills.forEach(pill => {if (pill.hidden) pill.hidden = false;});
    setBadgeCounter(row, pills.length, 2);
  }
  function bindBadgeToggle(row, update) {
    const toggle = document.createElement('button');
    toggle.type = 'button'; toggle.className = 'library-tags-toggle';
    row.pills.after(toggle);
    row.toggle = toggle;
    toggle.addEventListener('pointerdown', event => event.preventDefault());
    toggle.addEventListener('click', event => {
      event.stopPropagation();
      if (row.editor.contains(document.activeElement) && document.activeElement !== toggle) document.activeElement.blur();
      row.pills.classList.toggle('library-tags-expanded');
      update();
    });
  }

  // Compact cards retain their two-pill cap. The native table fits actual
  // one-line pill widths to the shared Title + Tags space.
  const cleanupTagRows = [];
  let refreshSearchTags;
  let initializedForm;
  function initializeTags(form, added, immediate = false) {
    if (form === initializedForm) {
      if (added) refreshSearchTags?.(added, immediate);
      return;
    }
    initializedForm = form;
    cleanupTagRows.splice(0).forEach(cleanup => cleanup());
    const table = form?.querySelector('#result_list');
    const header = table?.tHead;
    const title = header?.querySelector('.column-title_str');
    const tags = header?.querySelector('.column-tags_inline');
    const narrowViewport = matchMedia('(max-width: 1024px)');
    const label = tags?.querySelector('.text span, .text a');
    const labelRange = document.createRange();
    if (label) labelRange.selectNodeContents(label);
    const rows = [];
    let counterWidths = [];
    let frame = 0;
    let measuredContainerWidth;

    function spacing(element, properties) {
      const css = getComputedStyle(element);
      return properties.reduce((sum, name) => sum + (parseFloat(css[name]) || 0), 0);
    }
    function fitTableTags() {
      frame = 0;
      // Compact rows use a fixed two-pill limit. Check the actual CSS layout
      // on narrow screens before exposing every tag for an unused measurement.
      // On desktop, checking computed style here would force an extra layout.
      const compact = narrowViewport.matches && header && getComputedStyle(header).display === 'none';
      const dirty = compact ? [] : rows.filter(row => !row.measure);
      // Install all temporary measurement styles and probes before the first
      // geometry read, so the header and natural pills share one layout.
      const probes = dirty.length && title && tags ? prepareTagMeasurement(dirty) : [];
      measuredContainerWidth = table.parentElement.clientWidth;
      if (compact || !header?.getBoundingClientRect().height || !title || !tags) {
        clearTagMeasurement(probes);
        table?.classList.remove('library-tag-fit');
        table?.style.removeProperty('--library-tags-width');
        rows.forEach(updateCompactBadges);
        return;
      }
      const cap = Math.floor((title.getBoundingClientRect().width + tags.getBoundingClientRect().width) * 0.4);
      const headerDemand = label ? labelRange.getBoundingClientRect().width +
        spacing(label, ['paddingLeft', 'paddingRight']) + spacing(tags, ['paddingLeft', 'paddingRight']) : 0;
      if (dirty.length) {
        measureTags(dirty, probes);
        clearTagMeasurement(probes);
      }
      table.classList.add('library-tag-fit');
      const demand = Math.max(headerDemand, ...rows.map(row => row.measure.full));
      const width = Math.min(Math.ceil(demand), cap);
      const columnWidth = `${width}px`;
      if (table.style.getPropertyValue('--library-tags-width') !== columnWidth) {
        table.style.setProperty('--library-tags-width', columnWidth);
      }
      for (const row of rows) {
        const {widths, pillGap, editorGap, fixed, full} = row.measure;
        let visible = widths.length;
        if (full > width) {
          let used = fixed;
          // Keep a readable first label, even when its full text alone is wider
          // than the column. The flex item ellipsizes and +N counts only siblings.
          visible = Math.min(widths.length, 1);
          for (let i = 0; i < widths.length - 1; i++) {
            used += widths[i] + (i ? pillGap : 0);
            const hidden = widths.length - i - 1;
            const counter = counterWidths[String(hidden).length - 1] + editorGap;
            if (used + counter <= width) visible = i + 1;
          }
        }
        const showAll = row.pills.classList.contains('library-tags-expanded') ||
          row.editor.contains(document.activeElement) &&
          document.activeElement.matches('input, .tag-remove-btn');
        row.tags.forEach((pill, i) => {
          const hidden = !showAll && i >= visible;
          if (pill.hidden !== hidden) pill.hidden = hidden;
        });
        setBadgeCounter(row, widths.length, showAll ? widths.length : visible);
      }
    }
    function prepareTagMeasurement(dirty) {
      table.classList.add('library-tag-fit', 'library-tag-measuring');
      for (const row of dirty) row.tags = Array.from(row.pills.querySelectorAll('.tag-pill'));
      // A shared probe per digit count measures the exact +N width. Reserving
      // +10 can hide a chip that fits beside +9.
      const maxDigits = Math.max(...dirty.map(row => String(row.tags.length).length));
      const probes = [];
      for (let digits = counterWidths.length + 1; digits <= maxDigits; digits++) {
        const probe = dirty[0].toggle.cloneNode(false);
        probe.hidden = false;
        probe.textContent = `+${'1'.repeat(digits)}`;
        probes.push(probe);
      }
      if (probes.length) dirty[0].toggle.after(...probes);
      return probes;
    }
    function measureTags(dirty, probes) {
      for (const probe of probes) counterWidths.push(probe.getBoundingClientRect().width);
      for (const row of dirty) {
        const widths = row.tags.map(pill => pill.getBoundingClientRect().width);
        const pillGap = spacing(row.pills, ['columnGap']);
        const editorGap = spacing(row.editor, ['columnGap']);
        const fixed = spacing(row.cell, ['paddingLeft', 'paddingRight']) +
          spacing(row.editor, ['paddingLeft', 'paddingRight']) +
          (row.input ? spacing(row.input, ['minWidth']) + editorGap : 0);
        const full = widths.reduce((total, width, i) => total + width + (i ? pillGap : 0), fixed);
        row.measure = {widths, pillGap, editorGap, fixed, full};
      }
    }
    function clearTagMeasurement(probes) {
      probes.forEach(probe => probe.remove());
      table?.classList.remove('library-tag-measuring');
    }
    function scheduleFit() {
      if (!frame) frame = requestAnimationFrame(fitTableTags);
    }
    const bindings = new Map();
    function bindPills(pills) {
      const editor = pills.closest('.tag-editor-inline');
      const cell = pills.closest('td.field-tags_inline');
      const inTable = cell && cell.closest('table') === table;
      const row = {pills, editor, cell, input: editor.querySelector('.tag-inline-input-sm')};
      if (inTable) rows.push(row);
      const update = () => inTable ? scheduleFit() : updateCompactBadges(row);
      bindBadgeToggle(row, update);
      const observer = new MutationObserver(() => {
        row.measure = null;
        update();
      });
      observer.observe(pills, {childList: true});
      if (inTable) {
        editor.addEventListener('focusin', update);
        editor.addEventListener('focusout', update);
      }
      bindings.set(pills, () => observer.disconnect());
      updateCompactBadges(row);
    }
    form?.querySelectorAll('.tag-pills-inline').forEach(bindPills);
    cleanupTagRows.push(() => bindings.forEach(disconnect => disconnect()));
    refreshSearchTags = (added, immediate) => {
      for (const [pills, disconnect] of bindings) {
        if (!pills.isConnected) {
          disconnect();
          bindings.delete(pills);
        }
      }
      for (let i = rows.length - 1; i >= 0; i--) {
        if (!rows[i].pills.isConnected) rows.splice(i, 1);
      }
      for (const row of added) row.querySelectorAll('.tag-pills-inline').forEach(bindPills);
      if (!table || !rows.length) return;
      if (immediate) {
        cancelAnimationFrame(frame);
        fitTableTags();
      } else {
        scheduleFit();
      }
    };
    if (table) {
      let lastWidth;
      const observer = new ResizeObserver(([entry]) => {
        const width = entry.contentRect.width;
        // The first notification also fires at the size already fitted during
        // parsing. Refit only if that size changed, for example from a scrollbar.
        const changed = lastWidth === undefined ? entry.target.clientWidth !== measuredContainerWidth : width !== lastWidth;
        lastWidth = width;
        if (changed) scheduleFit();
      });
      observer.observe(table.parentElement);
      window.addEventListener('resize', scheduleFit);
      cleanupTagRows.push(() => {
        observer.disconnect();
        window.removeEventListener('resize', scheduleFit);
        cancelAnimationFrame(frame);
      });
      fitTableTags();
    }
  }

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

  const sidebars = new WeakMap();
  function initializeSidebar(sidebar) {
    if (!sidebar) return;
    const existing = sidebars.get(sidebar);
    if (existing) return existing;

    const library = sidebar.closest('.snapshot-library');
    const toggle = sidebar.querySelector('.folder-mobile-toggle');
    const viewport = matchMedia(document.body.matches('.model-snapshot.change-list') ? '(max-width: 1024px)' : '(max-width: 767px)');
    const mode = sidebar.dataset.mode || 'folders';
    const folderName = sidebar.querySelector('.folder-row:has([aria-current="page"])')?.dataset.folderName ||
      sidebar.querySelector('.library-entry [aria-current=page]')?.textContent.trim() ||
      sidebar.querySelector('.library-root-link').textContent;
    const modeDestinationKey = 'archivebox.sidebar-mode-destination';
    // Restore the tree before revealing its links. Waiting for DOMContentLoaded
    // briefly exposes every collapsed child, moving the next click to another row.
    const folderPath = (sidebar.dataset.folderPath || '').split(',').filter(Boolean);
    const folderMode = mode === 'folders';
    // Search pages include their own ancestors. Opening them must not
    // expand every matching date after the search is cleared.
    const searchTree = folderMode || mode === 'crawls';
    const search = sidebar.querySelector('.folder-search');
    const rows = [];
    const rowsById = new Map();
    const folderExpansionKey = folderMode ? 'archivebox.folder-expansion' : `archivebox.library-expansion.${sidebar.dataset.mode}`;
    const folderExpansion = new Map();
    const searchCollapsed = new Set();
    try {
      const saved = JSON.parse(localStorage.getItem(folderExpansionKey) || '{}');
      (saved.expanded || []).forEach(id => folderExpansion.set(id, true));
      (saved.collapsed || []).forEach(id => folderExpansion.set(id, false));
    } catch (_) {}
    const revealedFolders = new Set(folderPath.filter(id => folderExpansion.get(id) !== false));

    const state = {
      viewport, desktopHidden: false, mobileCollapsed: true, apply,
      rows, rowsById, folderExpansion, revealedFolders, searchCollapsed,
      saveFolderExpansion, isFolderExpanded, renderTree, initializeTreeRows,
    };
    try {state.desktopHidden = localStorage.getItem('archivebox.sidebar-hidden') === 'true';} catch (_) {}
    try {
      const destination = sessionStorage.getItem(modeDestinationKey);
      sessionStorage.removeItem(modeDestinationKey);
      if (viewport.matches && destination === location.pathname + location.search) state.mobileCollapsed = false;
    } catch (_) {}
    sidebar.querySelector('#library-mode-menu')?.addEventListener('click', event => {
      const link = event.target.closest('a[href]');
      if (!link || !viewport.matches || event.defaultPrevented || event.button !== 0 ||
          event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      // When the phone toolbar is the only reopen control, keep the current view.
      if (state.mobileCollapsed && link.dataset.sidebarModeLink === mode &&
          document.querySelector('.snapshot-mobile-mode')?.getClientRects().length) {
        event.preventDefault();
        event.currentTarget.hidePopover();
        state.mobileCollapsed = false;
        apply();
        toggle.focus();
        return;
      }
      try {sessionStorage.setItem(modeDestinationKey, link.pathname + link.search);} catch (_) {}
    });
    function apply() {
      const narrow = viewport.matches;
      const hidden = narrow ? state.mobileCollapsed : state.desktopHidden;
      sidebar.classList.toggle('is-collapsed', state.mobileCollapsed);
      library.classList.toggle('sidebar-hidden', !narrow && state.desktopHidden);
      toggle.setAttribute('aria-expanded', String(!hidden));
      toggle.setAttribute('aria-label', `${hidden ? 'Show' : 'Hide'} ${mode}`);
      toggle.title = toggle.getAttribute('aria-label');

      const reopen = library.querySelector('.folder-sidebar-reopen');
      if (!reopen) return;
      const caption = reopen.querySelector('span');
      if (caption.textContent !== folderName) caption.textContent = folderName;
      reopen.title = `Show ${mode} · ${folderName}`;
      reopen.setAttribute('aria-label', `Show ${mode}`);
      reopen.hidden = narrow || !state.desktopHidden;
    }
    function saveFolderExpansion() {
      const expanded = [], collapsed = [];
      for (const [id, open] of folderExpansion) (open ? expanded : collapsed).push(id);
      try {localStorage.setItem(folderExpansionKey, JSON.stringify({expanded, collapsed}));} catch (_) {}
    }
    function isFolderExpanded(id) {
      return searchTree && search.value.trim() ? !searchCollapsed.has(id) : revealedFolders.has(id) || folderExpansion.get(id) === true;
    }

    function initializeTreeRows() {
      rows.length = 0;
      rowsById.clear();
      for (const row of sidebar.querySelectorAll('.folder-row')) {
        rows.push(row);
        rowsById.set(row.dataset.folderId, row);
        // Consume the initial expansion once. Appending another page must
        // preserve branches that the user has since collapsed.
        if (row.hasAttribute('data-expanded')) {
          revealedFolders.add(row.dataset.folderId);
          row.removeAttribute('data-expanded');
        }
      }
    }
    // One handler also covers branches added later by search and pagination.
    sidebar.addEventListener('click', event => {
      const row = event.target.closest('.folder-toggle, .library-branch-label')?.closest('.folder-row');
      if (!row || !row.querySelector('.folder-toggle')) return;
      const id = row.dataset.folderId;
      const open = !isFolderExpanded(id);
      if (searchTree && search.value.trim()) {
        if (open) searchCollapsed.delete(id);
        else searchCollapsed.add(id);
      } else {
        revealedFolders.delete(id);
        folderExpansion.set(id, open);
        saveFolderExpansion();
        if (open && !row.dataset.childrenLoaded) state.loadChildren?.(row);
      }
      renderTree();
    });

    function renderTree() {
      if (!sidebar.hasAttribute('data-tree-navigation')) return;
      const loadedParents = searchTree && search.value.trim() ? new Set(rows.map(row => row.dataset.parentId)) : null;
      rows.forEach(row => {
        let parent = row.dataset.parentId;
        let hidden = false;
        while (parent) {
          if (!isFolderExpanded(parent)) hidden = true;
          parent = rowsById.get(parent)?.dataset.parentId;
        }
        if (row.hidden !== hidden) row.hidden = hidden;
        const toggle = row.querySelector('.folder-toggle');
        if (toggle) {
          const expanded = isFolderExpanded(row.dataset.folderId) && (!loadedParents || loadedParents.has(row.dataset.folderId));
          const label = `${expanded ? 'Collapse' : 'Expand'} ${row.dataset.folderName}`;
          if (toggle.getAttribute('aria-expanded') !== String(expanded)) {
            toggle.setAttribute('aria-expanded', String(expanded));
            row.querySelector('.library-branch-label')?.setAttribute('aria-expanded', String(expanded));
            toggle.setAttribute('aria-label', label);
            toggle.title = label;
          }
          if (expanded && !hidden && !loadedParents && !row.dataset.childrenRequested) state.loadChildren?.(row);
        }
      });
      sidebar.querySelectorAll('.library-child-more').forEach(button => {
        let parent = button.dataset.parent;
        let hidden = false;
        while (parent) {if (!isFolderExpanded(parent)) hidden = true; parent = rowsById.get(parent)?.dataset.parentId;}
        button.hidden = hidden || !button.dataset.cursor;
      });
    }
    initializeTreeRows();
    renderTree();
    sidebars.set(sidebar, state);
    apply();
    return state;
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
    liveRows, updateRows,
    get leaving() { return departure && !departure.aborted; },
    initializeTags,
    initializeSidebar,
    startSnapshotRows,
    finishSnapshotRows() {
      finishInitialRows?.();
      finishInitialRows = undefined;
    },
    bindCompactTags(pills) {
      const row = {pills, editor: pills.parentElement};
      bindBadgeToggle(row, () => updateCompactBadges(row));
      updateCompactBadges(row);
    },
  };
})();
