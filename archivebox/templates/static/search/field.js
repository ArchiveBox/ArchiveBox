(() => {
  if (window.archiveboxSearchField) return;
  // The sidebar and the results table live in separate scroll panes. They share
  // a base toolbar height, but a wrapped query (or its help) adds real rows.
  // Observe only the current results toolbar; streaming can replace it.
  const toolbarSize = new ResizeObserver(entries => {
    for (const {target, borderBoxSize} of entries) {
      // Only the sidebar heading consumes this property. Updating it on the
      // library would invalidate inherited styles throughout the results.
      const heading = target.closest('.snapshot-library')?.querySelector(':scope > .folder-sidebar > .folder-section-heading');
      const height = borderBoxSize[0].blockSize + 'px';
      if (heading && heading.style.getPropertyValue('--search-toolbar-height') !== height) {
        heading.style.setProperty('--search-toolbar-height', height);
      }
    }
  });
  window.archiveboxSearchField = ({target: root, detail: config}) => {
    // The machine affinity editor has its own fields and no snapshot suggestions.
    if (!root.dataset.suggestions) return;
    const toolbar = root.closest('#changelist-search')?.closest('.public-snapshot-toolbar, #toolbar');
    if (toolbar) {
      toolbarSize.disconnect();
      toolbarSize.observe(toolbar, {box: 'border-box'});
    }

    const hidden = root.querySelector('input[name]');
    // Visiting an old bookmarked mode URL still runs its original query.
    // Once edited, the field submits the new expression as typed.
    if (hidden.name === 'q') hidden.addEventListener('input', () => {
      if (hidden.form?.elements.search_mode) hidden.form.elements.search_mode.value = 'query';
    });

    const {lookup, lookups, advanced} = config;
    lookup.tag = lookup.tags; // Accept tag: on input, suggest only the canonical tags: spelling.
    for (const key of ['domain','url','linksto','linkedfrom']) lookup[key].className = 'host-filter';
    for (const key of ['after','before','bookmarked']) {
      lookup[key].valid = value => /^("?)\d{4}(-\d{2}){0,2}\1$/.test(value);
    }
    lookup.filetype.valid = value => /^(?:"[a-z0-9]+"|[a-z0-9]+)(?:,(?:"[a-z0-9]+"|[a-z0-9]+))*$/i.test(value);
    lookup.domain.ignoreCase = true;
    lookup.plugins.limit = Infinity;

    config.complete = (prefix, token, choices) => {
      if (advanced.plugins && prefix.length >= 3 && 'archiveresult__'.startsWith(prefix)) {
        choices.push({label:'archiveresult__', detail:'', icon:'database', replacement:token.neg+'archiveresult__', operator:true});
      }
      if (prefix.length >= 3 && 'url_count_'.startsWith(prefix) && lookups.has('url_count')) {
        const label = 'url_count__gt:1';
        choices.push({label, detail:'Multiple matching snapshots per URL', icon:'database', replacement:token.neg+label});
      }
    };
    config.lookupPath = (prefix, add) => {
      // Keep the scope in the replacement, but reuse the ordinary result
      // fields after a plugin, optional hook and optional status.
      const root = 'archiveresult__';
      let scope = root;
      const plugin = prefix.split('__')[1];
      if (advanced.plugins && prefix.startsWith(root)) {
        for (const name of Object.keys(advanced.plugins)) add(root+name+'__','Plugin');
        if (Object.hasOwn(advanced.plugins,plugin) && prefix.startsWith(root+plugin+'__')) {
          scope += plugin+'__';
          const hooks = advanced.plugins[plugin];
          for (const hook of hooks) add(scope+hook+'__','Hook');
          const hook = hooks.find(name => prefix.startsWith(scope+name+'__'));
          if (hook) scope += hook+'__';
          for (const status of advanced.statuses) add(scope+status+'__','Status');
          const status = advanced.statuses.find(name => prefix.startsWith(scope+name+'__'));
          if (status) scope += status+'__';
        }
      }
      return prefix.startsWith(scope) ? root+prefix.slice(scope.length) : prefix;
    };

    config.suggestions = url => {
      // The sidebar and Django filters already live in the list URL. Only
      // list editors inherit them; the separate Smart Folder builder has its own scope.
      const params = new URLSearchParams(location.search);
      for (const name of ['q','search_mode','p','page','o','sidebar']) params.delete(name);
      const view = root.closest('.snapshot-library #changelist-search')
        ? location.pathname + (params.size ? '?' + params : '') : '';
      if (view) url.searchParams.set('search_url', view);
    };
  };
  document.addEventListener('search:setup', window.archiveboxSearchField);
})();
