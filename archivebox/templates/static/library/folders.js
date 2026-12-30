window.archiveboxRefreshLibraryExportLinks = (doc, searchParams) => {
  // A search submission changes only q and search_mode. Preserve each live
  // sidebar link's own folder, sort, visibility and repeated filter values.
  function updateSearch(query, next) {
    for (const key of ['q', 'search_mode']) {
      if (next.has(key)) query.set(key, next.get(key));
      else query.delete(key);
    }
    return query;
  }
  document.querySelectorAll('a[data-export-format]').forEach(link => {
    const menu = link.closest('.folder-menu');
    const format = 'a[data-export-format="' + link.dataset.exportFormat + '"]';
    const nextLink = menu
      ? doc.getElementById(menu.id)?.querySelector(format)
      : doc.querySelector('.snapshot-export-links:not(.snapshot-export-menu) ' + format);
    if (nextLink) {
      link.dataset.exportRoute = nextLink.dataset.exportRoute;
      link.dataset.exportQuery = nextLink.dataset.exportQuery;
    } else if (searchParams || menu?.closest('.folder-row')) {
      // Independently paginated branches retain their scope during streamed search.
      const currentView = doc.getElementById('snapshot-export-menu-sidebar')?.querySelector(format);
      const next = searchParams || (currentView && new URLSearchParams(currentView.dataset.exportQuery));
      if (!next) return;
      link.dataset.exportQuery = updateSearch(new URLSearchParams(link.dataset.exportQuery), next).toString();
    }
    if (link.hasAttribute('href')) link.href = window.archiveboxExportURL(link);
  });
  document.querySelectorAll('[data-sidebar-mode-link]').forEach(link => {
    const next = doc.querySelector('[data-sidebar-mode-link="' + link.dataset.sidebarModeLink + '"]');
    if (next) link.setAttribute('href', next.getAttribute('href'));
    else if (searchParams) {
      const url = new URL(link.href);
      updateSearch(url.searchParams, searchParams);
      link.setAttribute('href', url.pathname + url.search);
    }
  });
};

// A lookahead lets expensive filters paint rows immediately. Ask once for
// just the paginator, using the same URL, permissions and repeated filters.
window.archiveboxLoadPagination = async () => {
  const current = document.querySelector('[data-pagination-pending]');
  if (!current) return;
  current.removeAttribute('data-pagination-pending');
  const url = location.pathname + location.search;
  // Let the initial rows paint before competing for an HTTP worker. A new
  // search may already have replaced this footer while the browser was busy.
  await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  if (!current.isConnected || location.pathname + location.search !== url) return;
  try {
    const response = await fetch(url, {headers: {'X-ArchiveBox-Search-Fragment': 'pagination'}, priority: 'low'});
    if (!response.ok || response.redirected) return;
    const template = document.createElement('template');
    template.innerHTML = await response.text();
    // A streamed search may have replaced the results during the count.
    if (!current.isConnected || location.pathname + location.search !== url) return;
    const footer = template.content.firstElementChild;
    if (current.matches('.public-pagination')) {
      if (!footer?.matches('.public-pagination[data-total]')) return;
      const {total, pages} = footer.dataset;
      const set = (selector, text) => {
        const element = document.querySelector(selector);
        if (element) element.textContent = text;
      };
      set('[data-public-total]', ' of ' + total);
      set('[data-public-pages]', ' of ' + pages);
      set('[data-public-snapshots]', ' (' + total + ')');
      set('.action-match-count-static', footer.querySelector('[data-pagination-count]').textContent);
      set('[data-mobile-count]', total);
    } else {
      const count = footer?.querySelector('[data-pagination-count]')?.textContent;
      if (!footer?.matches('.queryset-pagination[data-total]') || !count) return;
      const summary = current.closest('form')?.querySelector('.action-summary');
      if (summary) {
        const total = summary.querySelector('.action-total-select');
        if (total) total.textContent = count;
        const value = footer.dataset.total;
        Object.assign(summary.dataset, {countExact: 'true', countCached: 'false', displayCount: value, resultCount: value, fullResultCount: value});
        // Refresh mobile selection labels without resetting Django's checkboxes.
        summary.closest('form')?.dispatchEvent(new Event('change', {bubbles: true}));
      }
      // Keep keyboard focus and in-flight clicks on the existing controls
      // when confirming an estimate changes only the displayed total.
      const controls = current.querySelector('.queryset-pagination-controls');
      if (controls?.isEqualNode(footer.querySelector('.queryset-pagination-controls'))) {
        current.querySelector('.queryset-pagination-summary').replaceWith(footer.querySelector('.queryset-pagination-summary'));
        current.dataset.total = footer.dataset.total;
        return;
      }
    }
    current.replaceWith(footer);
  } catch {
    // Leave the original Next/Previous links usable if the count fails.
  }
};

document.addEventListener('DOMContentLoaded', () => {
  window.archiveboxLoadPagination();
  const sidebar = document.querySelector('.folder-sidebar');
  const dialog = document.querySelector('#folder-dialog');
  const folderForm = dialog?.querySelector('form');
  if (dialog) {
    const picker = sidebar ? null : document.querySelector('#id_folder');
    let editorVersion = 0;
    async function openFolder(button) {
      const version = ++editorVersion;
      // The same dialog also handles new folders and moves. Never show
      // the previous folder's owner while loading the next editor.
      const owner = dialog.querySelector('#folder-owner');
      owner.replaceChildren();
      dialog.querySelector('.folder-rule-layout').hidden = true;
      dialog.querySelector('.folder-options').hidden = true;
      dialog.classList.remove('has-rules');
      button.closest('.folder-menu:popover-open')?.hidePopover();
      folderForm.reset();
      dialog.dataset.mode=button.dataset.mode || 'edit';
      const moving=dialog.dataset.mode==='move';
      dialog.querySelector('.folder-name-field').hidden=moving;
      dialog.querySelector('.folder-move-field').hidden=!moving;
      dialog.querySelector('.folder-save').textContent=moving ? 'Move folder' : 'Save folder';
      folderForm.elements.folder_id.value = button.dataset.id || '';
      folderForm.elements.name.value = button.dataset.name || '';
      const parent = folderForm.elements.parent;
      const parentPicker = window.RecordPicker.mount(parent);
      parentPicker.reset();
      const parentId = button.dataset.parent || picker?.value || '';
      const row = button.closest('.folder-row');
      const label = picker?.value === parentId ? picker.selectedOptions[0]?.text :
        row?.dataset.folderId === parentId ? row.querySelector('.folder-link')?.title : null;
      for (const option of Array.from(parent.options)) {
        if (option.value && !option.dataset.pickerCommand) option.remove();
      }
      if (parentId && label) window.RecordPicker.selectChoice(parent, parentId, label);
      parent.dataset.pickerExclude = button.dataset.id || '';
      document.querySelector('#folder-dialog-title').textContent = moving ? 'Move folder' : button.dataset.id ? (button.dataset.smart === 'true' ? 'Edit smart folder rules' : 'Edit folder') : button.dataset.smart === 'true' ? 'New smart folder' : 'New folder';
      const subtitle = dialog.querySelector('#folder-dialog-subtitle');
      subtitle.hidden = moving || Boolean(button.dataset.id) || button.dataset.smart !== 'true';
      if (subtitle.hidden) dialog.removeAttribute('aria-describedby');
      else dialog.setAttribute('aria-describedby', subtitle.id);
      dialog.querySelector('.folder-form-error').textContent = '';
      dialog.showModal();
      (moving ? parent : folderForm.elements.name).focus();
      const kind = dialog.querySelector('#folder-kind');
      kind.disabled = true;
      folderForm.querySelector('[type=submit]').disabled = true;
      try {
        const url = new URL(folderForm.dataset.rulesUrl, location.href);
        if (button.dataset.id) url.searchParams.set('folder_id', button.dataset.id);
        const response = await fetch(url, {credentials:'same-origin'});
        if (!response.ok) throw new Error('Could not load folder rules.');
        const schema = await response.json();
        if (!dialog.open || version !== editorVersion) return;
        if (!moving && schema.owner_html) owner.innerHTML = schema.owner_html;
        setupRules(schema, button.dataset.smart === 'true', version);
        folderForm.querySelector('[type=submit]').disabled = false;
      } catch (error) {
        if (dialog.open && version === editorVersion) dialog.querySelector('.folder-form-error').textContent = error.message;
      }

    }
    function setupRules(schema, smart, version) {
      const kind = dialog.querySelector('#folder-kind');
      const layout = dialog.querySelector('.folder-rule-layout');
      const root = layout.querySelector('.folder-rules');
      const matches = layout.querySelector('.folder-matches');
      let previewTimer, previewRequest, lastPreview;
      function cancelPreview() {
        clearTimeout(previewTimer);
        previewRequest?.abort();
      }
      dialog.addEventListener('close', cancelPreview, {once:true});
      function previewRow(snapshot) {
        const row = element('div', 'folder-match');
        const monogram = element('span', 'folder-match-icon', (snapshot.domain || '?').slice(0, 1).toUpperCase());
        monogram.setAttribute('aria-hidden', 'true');
        const text = element('div', 'folder-match-body');
        text.append(element('strong', '', snapshot.title || snapshot.domain),
          element('small', '', [snapshot.domain, snapshot.date].filter(Boolean).join(' · ')));
        row.append(monogram, text);
        return row;
      }
      function schedulePreview(delay) {
        const serialized = folderForm.elements.rules.value;
        if (serialized === lastPreview) return;
        lastPreview = serialized;
        cancelPreview();
        matches.replaceChildren();
        if (!serialized || layout.hidden || layout.querySelector(':invalid') || dialog.querySelector('.folder-options :invalid')) return;
        previewTimer = setTimeout(() => {
          if (!dialog.open || version !== editorVersion) return;
          const controller = new AbortController();
          previewRequest = controller;
          const body = new FormData();
          for (const name of ['csrfmiddlewaretoken', 'folder_id', 'parent']) body.set(name, folderForm.elements[name].value);
          body.set('rules', serialized);
          const status = element('p');
          matches.append(status);
          const current = () => !controller.signal.aborted && dialog.open && version === editorVersion;
          async function load() {
            status.textContent = 'Loading…';
            try {
              // Bound automatic requests for sparse rules. Keep the cursor so
              // continuing a long preview or retrying an outage preserves its rows.
              for (let page = 0; page < 4; page++) {
                const response = await fetch(folderForm.dataset.rulesUrl, {method:'POST', body, credentials:'same-origin', signal:controller.signal});
                if (!current()) return;
                if (!response.ok) {
                  const error = await response.json().catch(() => ({}));
                  if (!current()) return;
                  status.textContent = error.error || `Preview unavailable (HTTP ${response.status}).`;
                  if (response.status >= 500 || response.status === 429) status.append(' ', button('Retry', load));
                  return;
                }
                const result = await response.json();
                if (!current()) return;
                status.before(...result.snapshots.map(previewRow));
                if (!result.next) {
                  if (matches.querySelector('.folder-match')) status.remove();
                  else status.textContent = 'No matching snapshots.';
                  return;
                }
                body.set('after', result.next);
              }
              status.replaceChildren(button('Continue preview', load));
            } catch (_) {
              if (current()) status.replaceChildren('Preview unavailable. ', button('Retry', load));
            }
          }
          load();
        }, delay);
      }
      const {limit: savedLimit, sort: savedSort, viewer: savedViewer, query: savedQuery = '', ...predicate} = schema.rules || {};
      let limit = savedLimit ?? '', sort = savedSort || '-created_at', viewer = savedViewer || '';
      dialog.dataset.viewer = viewer;
      const viewerFilter = dialog.querySelector('.folder-viewer-filter');
      const queryInput = folderForm.elements.folder_query;
      const advanced = layout.querySelector('.folder-advanced');
      const {picker, pickerLabel} = folderForm.elements.parent.dataset;      const folderPicker = {picker, pickerLabel};
      const editor = window.RuleQuery(root, schema, {
        value: predicate.field || predicate.op ? predicate : null,
        defaultRule: {field:'url', lookup:'icontains', value:''},
        disabled: schema.container,
        removeLabel: 'Remove advanced rules',
        onChange: serialize,
        negatives: {not_in_folder:'in_folder'},
        operatorLabels: {in_folder:'in folder', in_children:'in children of'},
        relatedUrl: folderForm.dataset.rulesUrl,
        pickers: {'core.folder': {dataset: folderPicker, placeholder:'Choose a folder'}},
        decorate: {'core.tag': window.applyTagColor},
        values: {
          folder(row, node, labels) {
            const options = node.lookup === 'in_children' ? [['self','This folder']] : [['*','ANY']];
            node.value ??= options[0][0];
            if (node.value !== options[0][0]) {
              options.push([node.value, labels.get('core.folder')?.get(String(node.value)) || 'Unavailable folder']);
            }
            const control = select(options, node.value, 'Folder', value => node.value=value);
            control.options[0].dataset.pickerFixed = '';
            Object.assign(control.dataset, folderPicker);
            row.append(control);
            window.RecordPicker.mount(control);
          },
        },
      });
      const {element, button, select, input} = editor;
      // Keep saved manual predicates intact. Opening or closing Advanced only
      // changes their presentation; it must never change folder membership.
      advanced.open = !!editor.value;
      layout.querySelector('.folder-query').hidden = schema.container;
      queryInput.value = savedQuery;
      queryInput.dispatchEvent(new Event('search:load'));
      queryInput.oninput = () => serialize(300);
      queryInput.onchange = () => serialize();
      if (schema.parent_choice) {
        const parent = folderForm.elements.parent;
        window.RecordPicker.selectChoice(parent, schema.parent_choice.id, schema.parent_choice.name);
      }
      smart ||= schema.rules !== null;
      kind.value = smart ? 'smart' : 'normal';
      kind.disabled = schema.container || Boolean(picker);
      if (smart && folderForm.elements.folder_id.value && dialog.dataset.mode!=='move') document.querySelector('#folder-dialog-title').textContent='Edit smart folder rules';
      function serialize(delay = 0) {
        const rules = editor.value;
        const options = {...(limit !== '' ? {limit:Number(limit)} : {}), ...(sort !== '-created_at' ? {sort} : {})};
        const query = queryInput.value.trim();
        const predicate = {...rules, ...(query ? {query} : {})};
        // Keep the viewer's filter separate so switching never edits the
        // user's expression, even if it contains the same term or an OR.
        if (viewer) options.viewer = viewer;
        const filter = schema.viewers[viewer]?.query;
        viewerFilter.hidden = !filter;
        viewerFilter.querySelector('code').textContent = filter || '';
        viewerFilter.querySelector('.boolean').hidden = !query && !rules;
        folderForm.elements.rules.value = kind.value === 'smart' ? JSON.stringify({...predicate, ...options}) : '';
        schedulePreview(delay);
      }
      function render() {
        root.replaceChildren(); layout.hidden=kind.value !== 'smart' || dialog.dataset.mode==='move';
        const options = dialog.querySelector('.folder-options');
        options.replaceChildren(); options.hidden=layout.hidden;
        dialog.classList.toggle('has-rules', !layout.hidden);
        if (!layout.hidden) {
          function option(label, control) {
            const wrapper=element('label','folder-option',label); wrapper.append(control); options.append(wrapper);
          }
          option('Sort by', select([...Object.entries(schema.sort_fields), ['?','Random']], sort.replace(/^-/, ''), 'Sort by', value => {
            sort=value==='?' ? '?' : (sort.startsWith('-') ? '-' : '')+value; render();
          }));
          if (sort!=='?') option('Direction', select([['desc','Descending'],['asc','Ascending']],sort.startsWith('-') ? 'desc' : 'asc','Sort direction', value => {
            sort=(value==='desc' ? '-' : '')+sort.replace(/^-/, '');
          }));
          const maximum=input('number',limit,'Limit',value => limit=value);
          maximum.required=false;maximum.min='1';maximum.step='1';maximum.inputMode='numeric';maximum.placeholder='No limit';
          option('Limit',maximum);
          const viewers = Object.entries(schema.viewers).map(([key, view]) => [key, view.title]);
          option('Viewer', select([['', 'Default'], ...viewers], viewer, 'Viewer', value => viewer=value));
          editor.render();
        } else serialize();
      }
      kind.onchange = render;
      render();
    }
    document.addEventListener('click', event => {
      const button = event.target.closest('.folder-new,.folder-edit');
      if (button) openFolder(button);
    });
    dialog.querySelectorAll('.folder-dialog-close').forEach(button => button.addEventListener('click', () => dialog.close()));
    folderForm.addEventListener('submit', async event => {
      event.preventDefault();
      const save = folderForm.querySelector('[type=submit]');
      save.disabled = true;
      dialog.querySelector('.folder-form-error').textContent = '';
      try {
        const data = new FormData(folderForm);
        const refreshTree = sidebar && !data.get('folder_id');
        const url = new URL(folderForm.action);
        if (refreshTree) {
          data.set('refresh_tree', '1');
          url.search = location.search;
        }
        const response = await fetch(url, {method:'POST', body:data, credentials:'same-origin'});
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || 'Could not save folder.');
        if (picker) {
          const label = result.path_label;
          window.RecordPicker.selectChoice(picker, result.id, label);
          picker.dispatchEvent(new Event('change', {bubbles:true}));
          dialog.close();
          picker.focus();
        } else if (refreshTree) {
          refreshFolderTree(result.folder_html, result.id, result.folder_next);
          dialog.close();
        } else {
          dialog.close();
          // A temporary switch in the library must not mask a newly saved
          // viewer when editing the folder that's already open.
          const current = new URL(location.href);
          const selected = dialog.querySelector('[aria-label="Viewer"]');
          if (selected && selected.value !== dialog.dataset.viewer && current.searchParams.get('folder') === result.id) {
            current.searchParams.delete('viewer');
            current.searchParams.delete('p');
            location.replace(current.href);
          } else location.reload();
        }
      } catch (error) {dialog.querySelector('.folder-form-error').textContent = error.message;}
      finally {save.disabled = false;}
    });
  }
  function configureMenu(menu, getButton) {
    // Move the menu outside the Django action bar so form styles cannot leak into it.
    if (menu.closest('.actions')) menu.closest('#changelist-form').after(menu);
    const exports = menu.querySelectorAll('[data-export-format]');
    const deleteActions = [
      [menu.querySelector('[data-entry-delete-tag]'), 'deleteTagUrl'],
      [menu.querySelector('[data-entry-delete-snapshots]'), 'deleteSnapshotsUrl'],
    ];
    const share = menu.querySelector('[data-sidebar-share]');
    share?.addEventListener('click', async event => {
      // The same click must not dismiss the dialog it just opened.
      event.stopPropagation();
      // Tags and domains reuse one menu across dynamically loaded rows.
      // Use its current trigger, never the active search or its result IDs.
      const row = getButton().closest('.library-entry, .folder-row');
      const link = row?.querySelector('a.library-link');
      if (!link) return;
      if (share.hasAttribute('data-copy-view')) {
        const label = share.querySelector('.folder-menu-label');
        try {
          await navigator.clipboard.writeText(link.href);
          label.textContent = 'Copied';
        } catch {
          window.prompt('Copy link', link.href);
        }
        return;
      }
      menu.hidePopover();
      getButton().dispatchEvent(new CustomEvent('archivebox:share', {bubbles:true, detail:{share, link}}));
    });
    const deleteSeparator = menu.querySelector('[data-entry-delete-separator]');
    function activate(trigger) {
      const entry = trigger.closest('.library-entry');
      if (!entry) return;
      menu.setAttribute('aria-label', entry.dataset.name);
      menu.dataset.entryValue = entry.dataset.filterValue;
      exports.forEach(link => {if (link.hasAttribute('href')) link.href = window.archiveboxExportURL(link);});
      const rename = menu.querySelector('[data-entry-rename]');
      if (rename) rename.hidden = !entry.dataset.tagRenameUrl;
      for (const [action, key] of deleteActions) {
        if (!action) continue;
        const url = entry.dataset[key];
        action.hidden = !url;
        if (action.form) action.form.action = url || '';
        else if (url) action.href = url;
        else action.removeAttribute('href');
      }
      if (deleteSeparator) deleteSeparator.hidden = !deleteActions.some(([action]) => action && !action.hidden);
    }
    if (menu.id === 'library-entry-menu') {
      menu.querySelector('[data-entry-rename]')?.addEventListener('click', () => {
        const entry = getButton().closest('[data-tag-rename-url]');
        if (!entry) return;
        menu.hidePopover();
        entry.dispatchEvent(new CustomEvent('tag-rename', {bubbles:true}));
      });
    }
    const removal = menu.querySelector('.folder-delete-snapshots');
    let removalGeneration = 0;
    async function refreshRemoval() {
      if (!removal || !folderForm) return;
      const generation = ++removalGeneration;
      removal.removeAttribute('href');
      removal.dataset.action = '';
      removal.setAttribute('aria-disabled', 'true');
      removal.querySelector('.folder-menu-label').textContent = 'Checking folder…';
      try {
        const url = new URL(folderForm.dataset.deleteUrl, location.href);
        url.searchParams.set('intent', 'empty_only');
        url.searchParams.set('folder_id', removal.dataset.folderId);
        const response = await fetch(url, {credentials:'same-origin'});
        if (!response.ok) throw new Error('Could not check folder.');
        const state = await response.json();
        if (['has_snapshots','has_children','can_delete'].some(key => typeof state[key] !== 'boolean')) throw new Error('Invalid folder state.');
        if (generation !== removalGeneration || !menu.matches(':popover-open')) return;
        removal.querySelector('.folder-menu-label').textContent = state.has_snapshots ? 'Delete snapshots' : 'Delete folder';
        if (state.has_snapshots && removal.dataset.canDeleteSnapshots === 'true') {
          removal.href = removal.dataset.deleteSnapshotsUrl;
          removal.dataset.action = 'snapshots';
        } else if (!state.has_snapshots && state.can_delete && !state.has_children) {
          removal.dataset.action = 'folder';
        }
        removal.title = state.has_children && !state.has_snapshots ? 'Move or delete child folders first.' : '';
        removal.setAttribute('aria-disabled', String(!removal.dataset.action));
      } catch (_error) {
        if (generation === removalGeneration) removal.querySelector('.folder-menu-label').textContent = 'Could not check folder';
      }
    }
    // Checking whether a smart folder can be deleted can run its whole
    // saved search. Do that only when the user chooses removal.
    removal?.addEventListener('click', async event => {
      if (!removal.dataset.action) {
        event.preventDefault();
        await refreshRemoval();
        return;
      }
      if (removal.dataset.action === 'snapshots') return;
      event.preventDefault();
      if (removal.dataset.action !== 'folder') return;
      if (!window.confirm(`Delete empty folder “${menu.getAttribute('aria-label')}”?`)) return;
      removal.dataset.action = '';
      removal.setAttribute('aria-disabled', 'true');
      const data = new FormData(folderForm);
      data.set('folder_id', removal.dataset.folderId);
      data.set('intent', 'empty_only');
      try {
        const response = await fetch(folderForm.dataset.deleteUrl, {method:'POST',body:data,credentials:'same-origin'});
        const result = await response.json();
        if (!response.ok || !result.deleted) throw new Error(result.error || 'Could not delete folder.');
        const url = new URL(location.href);
        if (url.searchParams.get('folder') === removal.dataset.folderId) {
          url.searchParams.delete('folder');
          url.searchParams.delete('folder_label');
        }
        location.assign(url.href);
      } catch (error) { window.alert(error.message); await refreshRemoval(); }
    });
    removal?.addEventListener('keydown', event => {
      if (event.key === 'Enter' || event.key === ' ') {event.preventDefault(); removal.click();}
    });
    function toggle(open) {
      if (open) {
        if (removal) {
          removal.setAttribute('aria-disabled', 'false');
          removal.querySelector('.folder-menu-label').textContent = 'Delete…';
        }
        if (share?.hasAttribute('data-copy-view')) share.querySelector('.folder-menu-label').textContent = 'Copy link';
      } else {
        if (removal) {
          removal.removeAttribute('href');
          removal.dataset.action = '';
          removal.setAttribute('aria-disabled', 'false');
          removal.querySelector('.folder-menu-label').textContent = 'Delete…';
        }
        removalGeneration++;
      }
    }
    return {activate, toggle};
  }
  window.archiveboxInitLibraryMenus = root => window.FolderSidebar.initializeMenus(root, configureMenu);
  window.archiveboxInitDomainRows = root => {
    window.archiveboxInitLibraryMenus(root);
    if (window.archiveboxLibraryLayout) {
      root.querySelectorAll('.domain-personas .tag-pills-inline').forEach(window.archiveboxLibraryLayout.bindCompactTags);
    }
  };
  window.archiveboxInitDomainRows(document);
  if (!sidebar) return;
  let form = document.querySelector('#changelist-form');
  function confirmScopedSnapshotDeletion() {
    if (location.hash !== '#delete-snapshots' || !['folder','tag','domain','persona','importer','crawl_schedule','crawl','crawl_date'].some(key => new URLSearchParams(location.search).has(key))) return false;
    const currentForm = document.querySelector('#changelist-form');
    const action = currentForm?.querySelector('select[name=action]');
    const selection = currentForm?.querySelector('input.action-select');
    const across = currentForm?.querySelector('input[name=select_across]');
    const submit = currentForm?.querySelector('button[name=index]');
    if (!selection || !across || !submit || !action?.querySelector('option[value=delete_selected]')) return false;
    history.replaceState(null, '', location.pathname + location.search);
    selection.checked = true;
    across.value = '1';
    action.value = 'delete_selected';
    // Django's existing action displays confirmation before requesting deletion.
    currentForm.requestSubmit(submit);
    return true;
  }
  window.addEventListener('hashchange', confirmScopedSnapshotDeletion);
  if (confirmScopedSnapshotDeletion()) return;
  const status = sidebar.querySelector('.folder-drop-status');
  const folderMode = sidebar.dataset.mode === 'folders';
  const treeNavigation = sidebar.hasAttribute('data-tree-navigation');
  const objectMode = treeNavigation && !folderMode;
  const search = sidebar.querySelector('.folder-search');
  const loading = sidebar.querySelector('.library-load-status');
  const sidebarLayout = window.FolderSidebar.initializeSidebar(sidebar);
  if (folderForm) window.FolderSidebar.initializeRename(sidebar, folderForm);
  const {rowsById, revealedFolders, renderTree, initializePaging} = sidebarLayout.tree;
  const paging = initializePaging({onRows: refreshRows, loadSearchChildren: !folderMode});
  const {refreshFolderTree, searchSidebar, toggleFolderSearch} = paging;
  function refreshRows() {
    window.archiveboxInitLibraryMenus(sidebar);
    if (sidebar.dataset.moveUrl && folderMode) {
      folderDrag.refresh();
    }
  }
  const deleteTagForm = sidebar.querySelector('#library-tag-delete-form');
  deleteTagForm?.addEventListener('submit', async event => {
    const menu = deleteTagForm.closest('.folder-menu');
    const tagId = menu.dataset.entryValue;
    deleteTagForm.elements.return_to.value = location.pathname + location.search;
    const filters = new URLSearchParams(location.search);
    if (['tag', 'tags__id__exact'].some(key => filters.get(key) === tagId)) return;
    event.preventDefault();
    const button = event.submitter;
    button.disabled = true;
    try {
      const response = await fetch(deleteTagForm.action, {
        method: 'POST',
        body: new FormData(deleteTagForm),
        headers: {Accept: 'application/json'},
        credentials: 'same-origin',
      });
      if (!response.ok || !(await response.json()).deleted) throw new Error('Could not delete tag.');
      menu.hidePopover();
      document.dispatchEvent(new CustomEvent('tag-deleted', {detail: tagId}));
      status.textContent = 'Tag deleted.';
      searchSidebar();
    } catch {
      status.textContent = 'Could not delete tag.';
    } finally {
      button.disabled = false;
    }
  });
  const searchToggle = sidebar.querySelector('.folder-search-toggle');
  const sectionLabel = sidebar.querySelector('.folder-section-label');
  const tagName = sidebar.querySelector('.library-tag-name');
  const addTag = tagName ? sidebar.querySelector('.library-add') : null;
  if (addTag) {
    let previousSearchOpen = false;
    function toggleTagInput(open) {
      if (tagName.disabled) return;
      if (open) previousSearchOpen = !search.hidden;
      tagName.hidden = !open;
      search.hidden = open || !previousSearchOpen;
      sectionLabel.hidden = open || previousSearchOpen;
      searchToggle.hidden = open;
      addTag.setAttribute('aria-expanded', String(open));
      addTag.setAttribute('aria-label', open ? 'Cancel new tag' : 'Add tag');
      addTag.title = open ? 'Cancel new tag' : 'Add tag';
      if (open) {tagName.value = ''; tagName.focus();}
      else {
        if (!paging.loading) loading.hidden = true;
        addTag.focus();
      }
    }
    addTag.addEventListener('click', () => toggleTagInput(tagName.hidden));
    tagName.addEventListener('keydown', async event => {
      if (event.key === 'Escape') {
        event.preventDefault(); event.stopPropagation(); toggleTagInput(false); return;
      }
      if (event.key !== 'Enter' || event.isComposing || tagName.disabled) return;
      event.preventDefault();
      if (!tagName.value.trim() || !tagName.reportValidity()) return;
      tagName.disabled = true; addTag.disabled = true;
      loading.hidden = false; loading.textContent = 'Creating tag…';
      try {
        const csrf = document.querySelector('[name=csrfmiddlewaretoken]')?.value || '';
        const response = await fetch(tagName.dataset.createUrl, {
          method:'POST', credentials:'same-origin',
          headers:{'Content-Type':'application/json', 'X-CSRFToken':csrf},
          body:JSON.stringify({name:tagName.value.trim()}),
        });
        const result = await response.json();
        if (!response.ok || !result.success) throw new Error(result.detail || 'Could not create tag.');
        tagName.disabled = false;
        toggleTagInput(false);
        search.value = result.tag_name;
        toggleFolderSearch(true);
        searchSidebar();
      } catch (error) {
        loading.textContent = error.message; loading.hidden = false;
      } finally {tagName.disabled = false; addTag.disabled = false;}
    });
  }
  const mobileViewport = sidebarLayout.viewport;
  let sidebarDwellTimer = null;
  function clearSidebarDwell() {
    clearTimeout(sidebarDwellTimer);
    sidebarDwellTimer = null;
  }
  mobileViewport.addEventListener('change', clearSidebarDwell);
  const params = new URLSearchParams(location.search);
  const domain = params.get('domain_label');
  if (sidebar.dataset.mode === 'domains' && domain && params.has('domain')) {
    // A domain deep link can land beyond the first page. Seek with the
    // existing sidebar search instead of walking every preceding page.
    revealedFolders.add(domain);
    sidebarLayout.desktopHidden = false;
    sidebarLayout.mobileCollapsed = false;
    sidebarLayout.apply();
    if (!rowsById.has(domain)) {
      search.value = domain;
      toggleFolderSearch(true);
      searchSidebar();
    } else {
      rowsById.get(domain).scrollIntoView({block: 'nearest'});
    }
    renderTree();
  }
  // Public folders share navigation and exports, but have no move endpoint.
  if (!sidebar.dataset.moveUrl) return;

  function selectionChanged() {
    const checked = form?.querySelector('input.action-select:checked');
    document.querySelectorAll('.actions-folder').forEach(field => {field.hidden = !checked;});
  }
  document.addEventListener('change', selectionChanged);
  let dragging = false;
  let badge;
  const mobileDragViewport = matchMedia('(max-width: 767px)');
  mobileDragViewport.addEventListener('change', () => {
    clearDrag();
    form?.querySelectorAll('input.action-select').forEach(input => {
      const row = input.closest('tr,.card');
      if (row) row.draggable = !mobileDragViewport.matches;
    });
    sidebar.querySelectorAll('[data-drag-initialized]').forEach(row => {
      row.draggable = !mobileDragViewport.matches;
    });
  });
  function clearDrag() {
    dragging = false;
    folderDrag.clear();
    clearSidebarDwell();
    document.body.classList.remove('dragging-snapshots');
    document.querySelectorAll('.snapshot-dragging,.drop-active,.drop-before,.drop-after').forEach(node => node.classList.remove('snapshot-dragging','drop-active','drop-before','drop-after'));
    badge?.remove();
  }
  // Reveal the desktop sidebar without focusing a control or changing the drop.
  function updateSidebarDwell(event) {
    if (!dragging || !event.dataTransfer?.types.includes('application/x-archivebox-snapshots') ||
        !sidebarLayout.desktopHidden || mobileViewport.matches || event.clientX < 0 || event.clientX > 18) {
      clearSidebarDwell();
      return;
    }
    if (sidebarDwellTimer !== null) return;
    sidebarDwellTimer = setTimeout(() => {
      sidebarDwellTimer = null;
      if (!dragging || !sidebarLayout.desktopHidden || mobileViewport.matches) return;
      sidebarLayout.showDesktopSidebar();
    }, 1000);
  }
  document.addEventListener('dragenter', updateSidebarDwell);
  document.addEventListener('dragover', updateSidebarDwell);
  document.addEventListener('dragleave', event => {
    if (!event.relatedTarget) clearSidebarDwell();
  });
  document.addEventListener('drop', clearSidebarDwell, true);
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape') clearSidebarDwell();
  });
  function initializeSnapshotDragging(root = form) {
    root?.querySelectorAll('input.action-select').forEach(checkbox => {
      const row = checkbox.closest('tr,.card');
      if (!row) return;
      row.draggable = !mobileDragViewport.matches;
      // Images and links otherwise start their own native drag instead of moving
      // the selected snapshots. Clicking those links still works normally.
      row.querySelectorAll('a,img').forEach(element => {element.draggable = false;});
      row.addEventListener('dragstart', event => {
        const target = event.target instanceof Element ? event.target : event.target.parentElement;
        if (target?.closest('button,input,select,.tag-editor-container,.tag-editor-inline')) {event.preventDefault(); return;}
        const across = form.querySelector('input.select-across')?.value === '1';
        if (!checkbox.checked && !across) {
          form.querySelectorAll('input.action-select').forEach(item => {item.checked = item === checkbox;});
          form.querySelectorAll('input.select-across').forEach(item => {item.value = '0';});
          checkbox.dispatchEvent(new Event('change', {bubbles:true}));
        }
        const checked = [...form.querySelectorAll('input.action-select:checked')];
        checked.forEach(item => item.closest('tr,.card')?.classList.add('snapshot-dragging'));
        dragging = true;
        document.body.classList.add('dragging-snapshots');
        event.dataTransfer.effectAllowed = 'move';
        event.dataTransfer.setData('application/x-archivebox-snapshots', JSON.stringify(checked.map(item => item.value)));
        badge = document.createElement('div'); badge.className = 'snapshot-drag-badge';
        badge.textContent = across ? 'Move all matching snapshots' : `Move ${checked.length} snapshot${checked.length === 1 ? '' : 's'}`;
        document.body.appendChild(badge); event.dataTransfer.setDragImage(badge, 16, 16);
        status.textContent = 'Drop on a folder to move.';
      });
      row.addEventListener('dragend', () => {clearDrag(); status.textContent = '';});
    });
  }
  const folderDrag = window.FolderSidebar.initializeDragging(sidebar, paging, {
    folderForm, folderMode, objectMode,
    folderType: 'application/x-archivebox-folder',
    isDragging: () => dragging,
    clearDrag,
    moveRows(target) {
      const destination = form.querySelector('[name=folder_destination]');
      const action = form.querySelector('select[name=action]');
      if (!destination || !action) {clearDrag(); status.textContent = 'Folder moves are unavailable for this account.'; return;}
      const id = target.dataset.smart === 'true' && target.dataset.container !== 'true' ? '' : target.dataset.folderId;
      window.RecordPicker.selectChoice(destination, id, target.querySelector('.folder-link')?.title || target.dataset.folderName);
      action.value = 'move_to_folder';
      clearDrag(); status.textContent = 'Moving snapshots…';
      form.requestSubmit(form.querySelector('button[name=index]'));
    },
  });
  let initializedForm;
  window.archiveboxInitLibraryRows = added => {
    if (added && form === initializedForm) {
      window.archiveboxLibraryLayout?.initializeTags(form, added);
      for (const row of added) {
        if (!objectMode) initializeSnapshotDragging(row);
        window.RecordPicker.initialize(row);
      }
      return;
    }
    sidebarLayout.apply();
    form = document.querySelector('#changelist-form');
    if (form !== initializedForm) {
      initializedForm = form;
      if (dragging) {
        clearDrag();
        status.textContent = '';
      }
      window.archiveboxLibraryLayout?.initializeTags(form);
      if (form) {
        window.RecordPicker.initialize(form);
        window.archiveboxInitLibraryMenus(form);
      }
      if (!objectMode) initializeSnapshotDragging();
    }
    selectionChanged();
  };
  window.archiveboxInitLibraryRows();
});
