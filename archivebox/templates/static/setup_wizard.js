(async function () {
  var wizard = document.getElementById('archivebox-setup-wizard');
  if (!wizard) return;

  const publicIndex = wizard.dataset.publicIndex === 'true';
  var archivedotorgInput = document.getElementById('archivebox-setup-archivedotorg');
  var hostingInputs = document.querySelectorAll('input[name="archivebox-hosting-location"]');
  var dnsInputs = document.querySelectorAll('input[name="archivebox-dns-mode"]');
  var tlsInputs = document.querySelectorAll('input[name="archivebox-tls-mode"]');
  var reviewButton = document.getElementById('archivebox-setup-review');
  var validationStatus = document.getElementById('archivebox-setup-validation');
  var probeTimer = null;
  var probeGeneration = 0;
  var currentPreview = null;
  var machineAdminUrl = new URL(wizard.dataset.machineAdminUrl, window.location.origin);
  if (window.location.pathname === machineAdminUrl.pathname && new URLSearchParams(window.location.search).has('BASE_URL')) {
    wizard.remove();
    return;
  }
  wizard.showModal();
  wizard.addEventListener('cancel', event => event.preventDefault());
  const section = name => wizard.querySelector('[data-section="' + name + '"]');
  const inputValue = input => input.type === 'checkbox' ? String(input.checked) : input.value;
  const parse = async response => new DOMParser().parseFromString(await response.text(), 'text/html');
  const machineUrl = machineAdminUrl.pathname + '?setup=1';
  // Move the original System Settings controls, including their masked
  // inputs, help and allowed choices. Keep only the rest of the admin form
  // for submission so unrelated settings stay inherited.
  let machineForm;
  try {
    const doc = await parse(await fetch(machineUrl));
    machineForm = doc.querySelector('#machine_form');
    const settings = machineForm.querySelector('#plugin-settings');
    for (const slot of wizard.querySelectorAll('[data-setting]')) {
      const input = settings.querySelector('.plugin-config-input[data-config-key="' + slot.dataset.setting + '"]');
      const row = input.closest('.plugin-config-field');
      if (slot.closest('[data-smtp]')) {
        row.remove();
        slot.append(input);
        if (input.disabled) slot.append(row.querySelector('.config-environment'));
        // Keep Details outside the label. Encryption combines the two hidden
        // protocol switches, so it has a single disclosure for both keys.
        if (!slot.hidden) slot.after(row.querySelector('.plugin-config-meta'));
      } else slot.append(row);
    }
    // Reuse the Machine plugin switch while retaining the first-run disclosure.
    const wayback = settings.querySelector('input[type=checkbox][data-config-key=ARCHIVEDOTORG_ENABLED]');
    wayback.id = archivedotorgInput.id;
    const waybackRow = wayback.closest('.plugin-card-main, .plugin-config-field');
    archivedotorgInput.closest('label').after(waybackRow.querySelector('.plugin-config-meta'));
    if (wayback.disabled) {
      const badge = waybackRow.querySelector('.config-environment');
      archivedotorgInput.parentElement.querySelector('b').append(badge);
    }
    archivedotorgInput.replaceWith(wayback);
    const auth = settings.querySelector('[data-plugin-name="authentication"] .plugin-config-details');
    // The SMTP fields were split between the main panel and Advanced.
    for (const group of auth.querySelectorAll('.config-field-section, .plugin-advanced')) {
      if (!group.querySelector('.plugin-config-input')) group.remove();
    }
    const advanced = auth.querySelector('.plugin-advanced > summary');
    if (advanced) advanced.textContent = 'Advanced';
    wizard.querySelector('[data-auth]').append(auth);
    settings.remove();
  } catch {
    validationStatus.textContent = 'Could not load System Settings. Reload to try again.';
    return;
  }
  const field = key => wizard.querySelector('.plugin-config-input[data-config-key="' + key + '"]');
  const baseUrlInput = field('BASE_URL');
  const securityModeInput = field('SERVER_SECURITY_MODE');
  const publicAddInput = field('PUBLIC_ADD_VIEW');
  const permissionsInput = field('PERMISSIONS');
  if (!baseUrlInput.disabled) baseUrlInput.value = wizard.dataset.baseUrl;
  if (!permissionsInput.disabled) permissionsInput.value = wizard.dataset.permissions;
  const original = new Map([...wizard.querySelectorAll('.plugin-config-input')].map(input => [input, inputValue(input)]));

  // Django accepts only one encryption mode. Preserve a custom SMTP port.
  const encryption = document.getElementById('archivebox-setup-encryption');
  const tls = field('EMAIL_USE_TLS'), ssl = field('EMAIL_USE_SSL'), port = field('EMAIL_PORT');
  const ports = {tls: '587', ssl: '465', none: '25'};
  encryption.value = ssl.checked ? 'ssl' : tls.checked ? 'tls' : 'none';
  // A forced false excludes just that protocol. A forced true determines
  // the whole selection because Django forbids enabling both protocols.
  for (const option of encryption.options) {
    option.disabled = [tls, ssl].some(input => input.disabled && input.checked !== (option.value === (input === tls ? 'tls' : 'ssl')));
  }
  if (tls.disabled || ssl.disabled) {
    encryption.disabled = [...encryption.options].filter(option => !option.disabled).length === 1;
    const badge = (tls.disabled ? tls : ssl).parentElement.querySelector('.config-environment');
    if (tls.disabled && ssl.disabled) badge.append(', ', ssl.parentElement.querySelector('.config-environment code'));
    encryption.parentElement.append(badge);
  }
  encryption.addEventListener('change', () => {
    const previous = ssl.checked ? 'ssl' : tls.checked ? 'tls' : 'none';
    if (!port.disabled && port.value === ports[previous]) port.value = ports[encryption.value];
    tls.checked = encryption.value === 'tls';
    ssl.checked = encryption.value === 'ssl';
  });

  // Load the large editors only on demand. Keep them mounted when collapsed
  // so switching sections preserves profile edits and OpenCode sign-in.
  wizard.querySelectorAll('details[data-section]').forEach(row => {
    const summary = row.querySelector('summary');
    const status = document.createElement('span');
    status.className = 'abx-setup-status';
    status.setAttribute('role', 'img');
    summary.prepend(status);
    function updateStatus() {
      status.setAttribute('aria-label', {ready: 'Ready', warning: 'Needs attention', pending: 'Checking', optional: 'Optional'}[row.dataset.status]);
    }
    new MutationObserver(updateStatus).observe(row, {attributes: true, attributeFilter: ['data-status']});
    updateStatus();
    const frame = row.querySelector('iframe');
    row.addEventListener('toggle', () => {
      if (!row.open) return;
      if (frame && !frame.src) frame.src = frame.dataset.src;
      summary.scrollIntoView({block: 'start'});
    });
    if (!frame) return;
    frame.addEventListener('load', () => {
      const doc = frame.contentDocument;
      if (row.dataset.section === 'persona') {
        // A URL fragment would scroll past Browser Import on first open.
        if (!doc.querySelector(frame.dataset.panel)) { row.dataset.status = 'warning'; return; }
        doc.querySelector('#persona_form').addEventListener('submit', event => event.preventDefault());
        // The editor already tracks changes and undos across all its widgets.
        const toolbar = doc.querySelector('.admin-toolbar:has(.ab-settings-save-top)');
        if (toolbar && row.dataset.status === 'optional') {
          const personaStatus = () => { row.dataset.status = toolbar.classList.contains('is-dirty') ? 'ready' : 'optional'; };
          new MutationObserver(personaStatus).observe(toolbar, {attributes: true, attributeFilter: ['class']});
          personaStatus();
        }
      } else if (row.dataset.section === 'storage') {
        const form = doc.querySelector('.storage form');
        if (!form) { row.dataset.status = 'warning'; return; }
        // Saving redirects the iframe to the picker without reloading the wizard.
        const saved = form.querySelector('[data-storage-location]');
        if (saved && !form.querySelector('[data-environment]')) {
          summary.querySelector('small').replaceChildren(...saved.cloneNode(true).childNodes);
        }
        // Browsing providers leaves the saved destination (local by default)
        // in effect. Only edits to the connection itself need saving.
        const fields = form.method === 'post' ? [...form.elements].filter(input => input.name) : [];
        const initial = fields.map(inputValue);
        function storageStatus() {
          const changed = !!form.querySelector('.errorlist') || fields.some((input, i) => inputValue(input) !== initial[i]);
          row.toggleAttribute('data-unsaved', changed);
          row.dataset.status = changed ? 'warning' : 'ready';
        }
        form.addEventListener('input', storageStatus);
        storageStatus();
      } else {
        const form = doc.querySelector('#providers-form');
        if (!form) { row.dataset.status = 'warning'; return; }
        row.removeAttribute('data-unsaved');
        form.addEventListener('input', () => {
          const edited = [...form.querySelectorAll('input:not([type=checkbox])')].some(input => input.value !== input.defaultValue);
          row.toggleAttribute('data-unsaved', edited);
        });
        // The editor knows which providers are connected through OpenCode.
        // Machine keys are masked, so read their status from the saved page.
        let machineReady = row.dataset.status === 'ready';
        function providerStatus() {
          row.dataset.status = machineReady || form.hasAttribute('data-connected') ? 'ready' : 'optional';
        }
        new MutationObserver(providerStatus).observe(form, {attributes:true, attributeFilter:['data-connected']});
        new MutationObserver(async () => {
          row.removeAttribute('data-unsaved');
          const doc = await parse(await fetch(machineAdminUrl));
          const current = doc.querySelector('[data-section="providers"]');
          if (current) machineReady = current.dataset.status === 'ready';
          providerStatus();
        }).observe(form.querySelector('[data-fields]'), {childList: true});
      }
    });
  });

  function selectedValue(inputs) {
    var selected = Array.prototype.find.call(inputs, function(input) { return input.checked; });
    return selected ? selected.value : '';
  }

  function selectValue(inputs, value) {
    Array.prototype.forEach.call(inputs, function(input) { input.checked = input.value === value; });
  }

  function initializeQuestionSections() {
    document.querySelectorAll('.abx-question[data-status-id]').forEach(function(question) {
      var status = document.getElementById(question.dataset.statusId);
      var toggle = question.querySelector('.abx-question-toggle');
      var toggleIcon = question.querySelector('.abx-question-toggle-icon');

      function setCollapsed(collapsed) {
        question.classList.toggle('is-collapsed', collapsed);
        toggle.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
        toggleIcon.textContent = collapsed ? '▸' : '▾';
      }

      function syncQuestionState() {
        var statusText = status.textContent.trim();
        var isValid = statusText.indexOf('✅') === 0;
        var isInvalid = statusText.indexOf('❌') === 0;
        question.classList.toggle('is-valid', isValid);
        question.classList.toggle('is-invalid', isInvalid);
        if (isValid) setCollapsed(true);
        if (isInvalid) setCollapsed(false);
      }

      toggle.addEventListener('click', function() {
        setCollapsed(!question.classList.contains('is-collapsed'));
      });
      new MutationObserver(syncQuestionState).observe(status, {childList: true, characterData: true, subtree: true});
      syncQuestionState();
    });
  }

  initializeQuestionSections();

  var detectedUrl = new URL(baseUrlInput.value.split(',')[0].trim());
  var detectedLocalhost = detectedUrl.hostname === 'localhost' || detectedUrl.hostname.endsWith('.localhost');
  if (detectedLocalhost) {
    selectValue(hostingInputs, 'localhost');
    selectValue(dnsInputs, 'localhost');
    selectValue(tlsInputs, 'localhost');
  } else {
    const remoteMode = securityModeInput.value === 'safe-subdomains-fullreplay' ? 'wildcard' : 'single';
    selectValue(dnsInputs, remoteMode);
    selectValue(tlsInputs, detectedUrl.protocol === 'https:' ? remoteMode : 'none');
  }

  function setPreviewValue(id, value) {
    document.getElementById(id).value = value;
  }

  function updateUrlComparison(configuredUrl, expectedAdminOrigin) {
    var browserUrl = window.location.origin;
    var status = document.getElementById('archivebox-setup-url-match');
    document.getElementById('archivebox-setup-browser-url').textContent = browserUrl;
    document.getElementById('archivebox-setup-configured-url').textContent = configuredUrl;
    if (configuredUrl.toLowerCase().split(',').map(url => url.trim()).includes(browserUrl.toLowerCase())) {
      status.className = 'abx-url-comparison-status is-match';
      status.textContent = '✅ Browser URL matches BASE_URL.';
    } else if (expectedAdminOrigin && browserUrl.toLowerCase() === expectedAdminOrigin.toLowerCase()) {
      status.className = 'abx-url-comparison-status is-match';
      status.textContent = '✅ Browser URL matches admin.BASE_URL as expected.';
    } else {
      status.className = 'abx-url-comparison-status is-warning';
      status.textContent = '⚠️ Browser URL does not match BASE_URL' + (expectedAdminOrigin ? ' or its expected admin URL.' : '.');
    }
  }

  function updatePreview() {
    var parsed;
    try {
      // Preview and probe the canonical address, but retain every validated
      // origin when saving so setup doesn't remove LAN or tailnet access.
      var origins = baseUrlInput.value.split(',').map(value => {
        const url = new URL(value.trim());
        if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password || url.pathname !== '/' || url.search || url.hash) throw new Error('Unsupported URL scheme');
        return url;
      });
      parsed = origins[0];
    } catch (error) {
      currentPreview = null;
      updateUrlComparison(baseUrlInput.value.trim() || '(invalid BASE_URL)', '');
      setInvalidSetup('Enter an http:// or https:// BASE_URL with only a hostname and optional port.');
      ['archivebox-preview-admin', 'archivebox-preview-api', 'archivebox-preview-index', 'archivebox-preview-snapshot', 'archivebox-preview-save', 'archivebox-preview-last'].forEach(function(id) { setPreviewValue(id, 'Enter a valid http:// or https:// BASE_URL'); });
      ['archivebox-preview-admin-status', 'archivebox-preview-api-status', 'archivebox-preview-index-status', 'archivebox-preview-snapshot-status', 'archivebox-preview-save-status', 'archivebox-preview-last-status'].forEach(function(id) { document.getElementById(id).textContent = '❌ Invalid BASE_URL'; });
      return;
    }

    var hostname = parsed.hostname.toLowerCase();
    var isLocalhost = hostname === 'localhost' || hostname.endsWith('.localhost');
    var selectedHosting = selectedValue(hostingInputs);
    var selectedDnsMode = selectedValue(dnsInputs);
    var selectedTlsMode = selectedValue(tlsInputs);
    var selectedLocalhost = selectedHosting === 'localhost' && selectedDnsMode === 'localhost' && selectedTlsMode === 'localhost';
    var usesSubdomains = securityModeInput.value === 'safe-subdomains-fullreplay' || (securityModeInput.value === 'auto' && selectedLocalhost);
    var archivedJavaScript = usesSubdomains || securityModeInput.value === 'unsafe-onedomain-noadmin' || securityModeInput.value === 'danger-onedomain-fullreplay';
    var controlPlaneEnabled = securityModeInput.value !== 'unsafe-onedomain-noadmin';
    var baseHost = parsed.host;
    var originFor = function(role) { return parsed.protocol + '//' + (usesSubdomains ? role + '.' + baseHost : baseHost); };
    var adminOrigin = originFor('admin');
    var webOrigin = originFor('web');
    var apiOrigin = originFor('api');
    var snapshotOrigin = usesSubdomains ? parsed.protocol + '//snap-456789abcdef.' + baseHost : webOrigin + '/snapshot/0123456789abcdef0123456789abcdef';
    var originalOrigin = webOrigin + '/original/reddit.com';
    var permission = permissionsInput.value;
    var httpsReady = selectedTlsMode === 'wildcard' || selectedTlsMode === 'single' || selectedTlsMode === 'localhost';
    var effectiveMode = document.getElementById('archivebox-setup-effective-mode');

    document.getElementById('archivebox-setup-wildcard-example').textContent = 'https://*.' + parsed.host;
    document.getElementById('archivebox-setup-base-url-example').textContent = parsed.origin;
    const baseUrls = origins.map(url => url.origin).join(', ');
    const browserOrigins = origins.map(url => {
      // Auto mode resolves each host separately. A bare IP has no admin
      // subdomain even when the canonical hostname supports snapshot subdomains.
      const isolated = securityModeInput.value === 'auto' ? url.hostname.endsWith('.localhost') : usesSubdomains;
      return isolated ? url.protocol + '//admin.' + url.host : url.origin;
    });
    updateUrlComparison(baseUrls, browserOrigins.find(url => url === window.location.origin) || adminOrigin);

    if (securityModeInput.value === 'auto') {
      effectiveMode.textContent = selectedLocalhost
        ? 'Effective result for this BASE_URL: archived JavaScript runs on isolated snapshot subdomains. Localhost needs no DNS or HTTPS setup.'
        : 'Effective result for this BASE_URL: one domain with archived JavaScript disabled. Only one DNS record is needed; HTTPS unlocks viewers that use service workers.';
    } else if (securityModeInput.value === 'safe-onedomain-nojsreplay') {
      effectiveMode.textContent = 'Effective result: one domain with archived JavaScript disabled. Only one DNS record is needed; ' + (httpsReady ? 'viewers that use service workers are available.' : 'add HTTPS to enable viewers that use service workers.');
    } else if (securityModeInput.value === 'safe-subdomains-fullreplay') {
      effectiveMode.textContent = selectedLocalhost
        ? 'Effective result: archived JavaScript runs on isolated snapshot subdomains with no manual DNS or HTTPS setup.'
        : 'Effective result: archived JavaScript runs on isolated snapshot subdomains. Configure wildcard DNS and a wildcard HTTPS certificate for the snapshot subdomains.';
    } else if (securityModeInput.value === 'unsafe-onedomain-noadmin') {
      effectiveMode.textContent = 'Effective result: archived JavaScript runs on one shared domain, with login, admin, API, submissions, and mutations disabled.';
    } else {
      effectiveMode.textContent = 'Effective result: archived JavaScript shares a domain with the admin UI and API. Malicious archived JavaScript can compromise the archive and your browser session.';
    }

    setPreviewValue('archivebox-preview-admin', adminOrigin + '/admin/');
    setPreviewValue('archivebox-preview-api', apiOrigin + '/api/v1/docs');
    setPreviewValue('archivebox-preview-index', webOrigin + '/public/');
    setPreviewValue('archivebox-preview-snapshot', snapshotOrigin + '/');
    setPreviewValue('archivebox-preview-save', webOrigin + '/web/https://example.com');
    setPreviewValue('archivebox-preview-last', originalOrigin + '/r/somesubpage');

    var routeSemantics = {
      admin: controlPlaneEnabled ? 'Admin login required' : 'Disabled in this mode',
      api: controlPlaneEnabled ? 'Available; access-controlled' : 'Disabled in this mode',
      index: publicIndex ? 'Anonymous index enabled' : 'Sign-in required',
      snapshot: permission === 'private' ? (controlPlaneEnabled ? 'Owner and recipients' : 'Private content unavailable') : (permission === 'unlisted' ? 'Anyone with URL' : 'Anonymous and listed'),
      save: controlPlaneEnabled ? (publicAddInput.checked ? 'Staff sign-in' : 'Staff only') : 'Submissions disabled',
      last: permission === 'private' ? (controlPlaneEnabled ? 'Owner and recipients' : 'Private content unavailable') : 'Anonymous direct access',
    };
    document.getElementById('archivebox-preview-admin-status').textContent = '⏳ Testing · ' + routeSemantics.admin;
    document.getElementById('archivebox-preview-api-status').textContent = '⏳ Testing · ' + routeSemantics.api;
    document.getElementById('archivebox-preview-index-status').textContent = '⏳ Testing · ' + routeSemantics.index;
    document.getElementById('archivebox-preview-snapshot-status').textContent = '⏳ Testing host · ' + routeSemantics.snapshot;
    document.getElementById('archivebox-preview-save-status').textContent = '⏳ Testing web host · ' + routeSemantics.save;
    document.getElementById('archivebox-preview-last-status').textContent = '⏳ Testing host · ' + routeSemantics.last;

    document.getElementById('archivebox-preview-dns').textContent = selectedDnsMode === 'localhost'
      ? '✅ No manual DNS setup is needed with localhost.'
      : (selectedDnsMode === 'wildcard' ? '✱ Configure wildcard DNS for the base hostname and all *.hostname subdomains.' : (selectedDnsMode === 'single' ? '🔢 Configure one A/AAAA/CNAME or /etc/hosts entry for the base hostname.' : '❌ Choose a DNS mode.'));
    document.getElementById('archivebox-preview-tls').textContent = selectedTlsMode === 'localhost'
      ? '✅ No HTTPS setup is needed with localhost.'
      : (selectedTlsMode === 'wildcard' ? '✱ Configure a browser-trusted wildcard HTTPS certificate.' : (selectedTlsMode === 'single' ? '🔒 Configure one browser-trusted HTTPS certificate for the base hostname.' : (selectedTlsMode === 'none' ? '⚠️ Direct HTTP selected; in-browser WARC viewing will not work.' : '❌ Choose an ingress and TLS mode.')));
    document.getElementById('archivebox-preview-warc').textContent = httpsReady ? '✅ Available' : '❌ Requires HTTPS (or localhost)';
    document.getElementById('archivebox-preview-js').textContent = archivedJavaScript ? (usesSubdomains ? '✅ Available with per-snapshot isolation' : '⚠️ Available on the shared archive origin') : '❌ Archived JavaScript is disabled';

    var risks = [];
    if (usesSubdomains) {
      risks.push('✅ Snapshot origins are isolated from the admin UI, API, and other snapshots.');
    } else if (securityModeInput.value === 'unsafe-onedomain-noadmin') {
      risks.push('⚠️ Untrusted archived JavaScript can read any anonymous public or unlisted archive content on the shared origin. Admin UI, API, login, submissions, and all state-changing requests are disabled; private snapshots are unavailable because every visitor is anonymous.');
    } else if (securityModeInput.value === 'danger-onedomain-fullreplay') {
      risks.push('🛑 Malicious archived JavaScript shares an origin with the archive index, every reachable snapshot, saved headers, admin UI, and REST API. It can trivially read sensitive data and use your authenticated browser to change configuration, install or invoke binaries, archive intranet URLs, or delete data. Use only on a disposable isolated server with no secrets or trusted browser session.');
    } else {
      risks.push('⚠️ UI, API, and archived pages share one origin. CSP disables risky archived scripts, but a CSP or content-type bypass could expose the archive index, other snapshots, saved headers, admin pages, API data, and canonical-host mutations.');
    }
    if (!publicIndex) {
      risks.push('✅ Anonymous visitors cannot browse the snapshot index.');
    } else {
      risks.push('⚠️ Anonymous visitors can browse the public snapshot index; saved URLs may contain private share tokens or other secrets.');
    }
    risks.push(!controlPlaneEnabled
      ? '✅ URL submission and other state-changing requests are disabled for everyone in this read-only mode.'
      : '✅ Staff with Add Crawl permission can submit URLs.');
    risks.push(permission === 'public'
      ? '⚠️ New snapshots are listed and readable anonymously. Archived pages, metadata, headers, cookies, PII, and API keys captured in an archive may become public.'
      : (permission === 'unlisted' ? '⚠️ New snapshots are hidden from listings but remain readable by anyone who discovers or receives their URL.' : (controlPlaneEnabled ? '✅ Owners choose who can open private snapshots.' : '⚠️ Read-only public archive disables sign-in, so private snapshots are unavailable.')));
    document.getElementById('archivebox-setup-risks').innerHTML = risks.map(function(risk) { return '<li>' + risk + '</li>'; }).join('');

    currentPreview = {
      parsed: parsed,
      baseUrls: baseUrls,
      isLocalhost: isLocalhost,
      usesSubdomains: usesSubdomains,
      controlPlaneEnabled: controlPlaneEnabled,
      routeSemantics: routeSemantics,
      adminUrl: adminOrigin + '/admin/login/',
      apiUrl: apiOrigin + '/api/v1/docs',
      indexUrl: webOrigin + '/public/',
      webHealthUrl: webOrigin + '/health/',
      snapshotHealthUrl: (usesSubdomains ? snapshotOrigin : webOrigin) + '/health/',
      originalHealthUrl: webOrigin + '/health/',
      browserOrigins: browserOrigins,
      expectedBrowserOrigin: usesSubdomains ? adminOrigin : parsed.origin,
    };
    updateOptionGuidance();
    scheduleAccessChecks();
  }

  function updateOptionGuidance() {
    var hosting = selectedValue(hostingInputs);
    var dnsMode = selectedValue(dnsInputs);
    var tlsMode = selectedValue(tlsInputs);
    var desiredScheme = tlsMode === 'wildcard' || tlsMode === 'single' ? 'https://' : 'http://';
    var exampleBaseHost = currentPreview ? currentPreview.parsed.hostname : 'archivebox.example.com';
    var exampleWildcardHost = '*.' + exampleBaseHost;
    var exampleBaseUrl = desiredScheme + exampleBaseHost;
    var exampleWildcardUrl = desiredScheme + exampleWildcardHost;
    var exampleAdminUrl = desiredScheme + (dnsMode === 'wildcard' ? 'admin.' + exampleBaseHost : exampleBaseHost) + '/admin/';
    var localhostAdminUrl = 'http://admin.archivebox.localhost' + (detectedUrl.port ? ':' + detectedUrl.port : '') + '/admin/';

    document.getElementById('archivebox-setup-hosting-status').textContent = hosting === 'localhost'
      ? '❌ Visit ' + localhostAdminUrl + ' from the same machine to continue setup.'
      : (hosting === 'private'
        ? '❌ Configure a LAN, VPN, Tailscale, or intranet hostname/IP such as ' + exampleBaseHost + ' pointing to this ArchiveBox server. The URL will have the shape ' + exampleBaseUrl + '; visit ' + exampleAdminUrl + ' to continue setup.'
        : (hosting === 'public'
          ? '❌ Point public DNS for a hostname such as ' + exampleBaseHost + ' to this ArchiveBox server or ingress. The URL will have the shape ' + exampleBaseUrl + '; visit ' + exampleAdminUrl + ' to continue setup.'
          : '❌ Choose where this server is hosted. Your choice will not be changed automatically.'));
    document.getElementById('archivebox-setup-dns-status').textContent = dnsMode === 'localhost'
      ? '❌ Visit ' + localhostAdminUrl + ' from the same machine to continue setup. No DNS record is needed.'
      : (dnsMode === 'wildcard'
        ? '❌ Create DNS records for ' + exampleBaseHost + ' and ' + exampleWildcardHost + ' pointing to this ArchiveBox server or ingress. The wildcard URL will have the shape ' + exampleWildcardUrl + '; visit ' + exampleAdminUrl + ' to continue setup.'
        : (dnsMode === 'single'
          ? '❌ Create one A/AAAA/CNAME record or /etc/hosts entry for ' + exampleBaseHost + ' pointing to this ArchiveBox server. The URL will have the shape ' + exampleBaseUrl + '; visit ' + exampleAdminUrl + ' to continue setup.'
          : '❌ Choose a DNS mode. Your choice will not be changed automatically.'));
    document.getElementById('archivebox-setup-tls-status').textContent = tlsMode === 'localhost'
      ? '❌ Visit ' + localhostAdminUrl + ' from this machine to continue setup. No certificate is needed.'
      : (tlsMode === 'wildcard'
        ? '❌ In your ingress provider, proxy to ArchiveBox on port 5797 and configure one browser-trusted certificate covering ' + exampleBaseHost + ' and ' + exampleWildcardHost + ', normally through DNS-01. Never enable on-demand TLS or request individual snapshot certificates. Visit ' + exampleAdminUrl + ' to continue setup.'
        : (tlsMode === 'single'
          ? '❌ In your ingress provider, proxy to ArchiveBox on port 5797 and configure one browser-trusted certificate for ' + exampleBaseHost + '. Visit ' + exampleAdminUrl + ' to continue setup.'
          : (tlsMode === 'none'
            ? '❌ Expose this ArchiveBox server directly over HTTP without a separate ingress or SSL termination service. Visit ' + exampleAdminUrl + ' to continue setup. In-browser WARC viewing will remain disabled unless browsing through localhost or HTTPS.'
            : '❌ Choose an ingress and TLS mode. Your choice will not be changed automatically.')));
    document.getElementById('archivebox-setup-wildcard-help').hidden = dnsMode === 'localhost';
  }

  function probeUrl(url, generation, requireArchiveBoxHealth) {
    var controller = new AbortController();
    var timeout = window.setTimeout(function() { controller.abort(); }, 5000);
    var target = new URL(url);
    target.searchParams.set('archivebox_setup_probe', String(generation));
    return fetch(target.toString(), {
      method: 'GET',
      mode: requireArchiveBoxHealth ? 'cors' : 'no-cors',
      credentials: 'omit',
      cache: 'no-store',
      redirect: 'follow',
      signal: controller.signal,
    }).then(function(response) {
      window.clearTimeout(timeout);
      return requireArchiveBoxHealth
        ? response.ok && response.headers.get('X-ArchiveBox-Health') === 'OK'
        : true;
    }).catch(function() {
      window.clearTimeout(timeout);
      return false;
    });
  }

  function setRouteCheck(id, reachable, semantic, noun) {
    document.getElementById(id).textContent = (reachable ? '✅ ' + noun + ' reachable' : '❌ ' + noun + ' unreachable') + ' · ' + semantic;
  }

  function setValidationState(state, message = '') {
    section('ingress').dataset.status = state === 'success' ? 'ready' : state === 'testing' ? 'pending' : 'warning';
    reviewButton.disabled = state !== 'success';
    validationStatus.textContent = message;
  }

  function setInvalidSetup(message) {
    setValidationState('', message);
    ['archivebox-preview-admin-status', 'archivebox-preview-api-status', 'archivebox-preview-index-status', 'archivebox-preview-snapshot-status', 'archivebox-preview-save-status', 'archivebox-preview-last-status'].forEach(function(id) {
      var status = document.getElementById(id);
      if (status.textContent.indexOf('⏳') === 0) status.textContent = '⏸ Waiting for a matching browser URL and valid setup options';
    });
  }

  function scheduleAccessChecks() {
    window.clearTimeout(probeTimer);
    setValidationState('testing');
    probeTimer = window.setTimeout(runAccessChecks, 450);
  }

  function runAccessChecks() {
    var preview = currentPreview;
    var hosting = selectedValue(hostingInputs);
    var dnsMode = selectedValue(dnsInputs);
    var tlsMode = selectedValue(tlsInputs);
    if (!preview || !hosting || !dnsMode || !tlsMode) {
      setInvalidSetup('Choose hosting, DNS, and HTTPS/ingress options to test this setup.');
      return;
    }
    if (tlsMode === 'single' && dnsMode !== 'single') {
      setInvalidSetup('Single-domain HTTPS is only allowed with Single-domain DNS. Choose Single-domain DNS or use a TLS option that covers the selected DNS mode.');
      return;
    }
    if (hosting === 'public' && tlsMode === 'none') {
      setInvalidSetup('Public servers require HTTPS. Configure a single-domain or wildcard certificate in your ingress provider, then visit the HTTPS admin URL to continue.');
      return;
    }
    if (preview.isLocalhost && hosting !== 'localhost') {
      setInvalidSetup('The detected BASE_URL is local-only, but ' + (hosting === 'private' ? 'Private Server' : 'Public Server') + ' is selected. Finish the selected DNS or ingress setup, then visit the new ArchiveBox admin URL to continue.');
      return;
    }
    if (!preview.isLocalhost && hosting === 'localhost') {
      setInvalidSetup('This page is not open through localhost. Choose the matching hosting option, or visit the intended *.localhost admin URL to continue.');
      return;
    }
    if (preview.isLocalhost && dnsMode !== 'localhost') {
      setInvalidSetup('This page is open through localhost, but ' + (dnsMode === 'wildcard' ? 'wildcard DNS' : 'single-domain DNS') + ' is selected. Finish that DNS setup, then visit the new ArchiveBox admin URL to continue.');
      return;
    }
    if (!preview.isLocalhost && dnsMode === 'localhost') {
      setInvalidSetup('This page is not open through localhost DNS. Choose the matching DNS option, or visit the intended *.localhost admin URL to continue.');
      return;
    }
    if (preview.isLocalhost && tlsMode !== 'localhost') {
      setInvalidSetup('This page is open through localhost, but a separate ingress/TLS mode is selected. Finish that ingress setup, then visit the new ArchiveBox admin URL to continue.');
      return;
    }
    if (!preview.isLocalhost && tlsMode === 'localhost') {
      setInvalidSetup('Localhost ingress mode only works with a .localhost BASE_URL. Choose the ingress/TLS setup used by ' + preview.parsed.hostname + '.');
      return;
    }
    if ((dnsMode === 'wildcard' || dnsMode === 'localhost') !== preview.usesSubdomains) {
      setInvalidSetup('The selected SERVER_SECURITY_MODE does not match the selected DNS mode.');
      return;
    }
    if ((tlsMode === 'wildcard' || tlsMode === 'single') && preview.parsed.protocol !== 'https:') {
      setInvalidSetup('The selected HTTPS mode requires an https:// BASE_URL.');
      return;
    }
    if (tlsMode === 'none' && preview.parsed.protocol !== 'http:') {
      setInvalidSetup('Direct access without separate ingress / SSL termination requires an http:// BASE_URL.');
      return;
    }
    var expectedAdminUrl = preview.expectedBrowserOrigin + '/admin/';
    if (!preview.browserOrigins.includes(window.location.origin)) {
      setInvalidSetup('This wizard is open at ' + window.location.origin + ', but these settings are available at ' + preview.expectedBrowserOrigin + '. Finish the selected DNS, ingress, and TLS setup, then visit ' + expectedAdminUrl + ' to continue.');
      return;
    }

    updateOptionGuidance();
    var dnsGuidance = document.getElementById('archivebox-setup-dns-status').textContent;
    var tlsGuidance = document.getElementById('archivebox-setup-tls-status').textContent;
    document.getElementById('archivebox-setup-hosting-status').textContent = '✅ Current browser URL matches this hosting choice.';
    document.getElementById('archivebox-setup-dns-status').textContent = dnsGuidance;
    document.getElementById('archivebox-setup-tls-status').textContent = tlsGuidance;

    var generation = ++probeGeneration;
    var checks = {
      admin: probeUrl(preview.adminUrl, generation),
      api: probeUrl(preview.apiUrl, generation),
      index: probeUrl(preview.indexUrl, generation),
      web: probeUrl(preview.webHealthUrl, generation, true),
      snapshot: probeUrl(preview.snapshotHealthUrl, generation, true),
      original: probeUrl(preview.originalHealthUrl, generation, true),
    };
    Promise.all(Object.keys(checks).map(function(key) { return checks[key].then(function(ok) { return [key, ok]; }); })).then(function(entries) {
      if (generation !== probeGeneration || preview !== currentPreview) return;
      var results = {};
      entries.forEach(function(entry) { results[entry[0]] = entry[1]; });
      setRouteCheck('archivebox-preview-admin-status', results.admin, preview.routeSemantics.admin, 'Admin URL');
      setRouteCheck('archivebox-preview-api-status', results.api, preview.routeSemantics.api, 'API URL');
      setRouteCheck('archivebox-preview-index-status', results.index, preview.routeSemantics.index, 'Public index');
      setRouteCheck('archivebox-preview-snapshot-status', results.snapshot, preview.routeSemantics.snapshot, 'Snapshot host');
      setRouteCheck('archivebox-preview-save-status', results.web, preview.routeSemantics.save, 'Web host');
      setRouteCheck('archivebox-preview-last-status', results.original, preview.routeSemantics.last, 'Last-save host');

      var coreReachable = results.admin && results.api && results.index && results.web && results.snapshot;
      document.getElementById('archivebox-setup-dns-status').textContent = coreReachable
        ? '✅ Browser requests reached the configured ' + (dnsMode === 'wildcard' || dnsMode === 'localhost' ? 'role and snapshot subdomains.' : 'single ArchiveBox hostname.')
        : dnsGuidance + ' One or more configured ArchiveBox hosts are still unreachable.';
      if (tlsMode === 'wildcard' || tlsMode === 'single') {
        document.getElementById('archivebox-setup-tls-status').textContent = coreReachable
          ? '✅ Browser-trusted HTTPS reached every configured ArchiveBox URL.'
          : tlsGuidance + ' HTTPS is still unreachable for one or more configured ArchiveBox URLs.';
      } else {
        document.getElementById('archivebox-setup-tls-status').textContent = coreReachable ? '✅ Direct HTTP access reached every configured ArchiveBox URL.' : tlsGuidance + ' Direct HTTP access is still unreachable.';
      }
      if (!coreReachable) {
        setInvalidSetup('Check the server address in Ingress and try again.');
        return;
      }

      setValidationState('success', results.original ? '' : 'The last-save shortcut did not respond.');
    });
  }

  [publicAddInput, permissionsInput].forEach(function(input) {
    input.addEventListener('input', updatePreview);
  });
  baseUrlInput.addEventListener('input', updatePreview);
  securityModeInput.addEventListener('change', updatePreview);
  [hostingInputs, dnsInputs, tlsInputs].forEach(function(inputs) {
    Array.prototype.forEach.call(inputs, function(input) { input.addEventListener('change', updatePreview); });
  });
  document.getElementById('archivebox-setup-retry').addEventListener('click', function() { scheduleAccessChecks(); });
  document.getElementById('archivebox-setup-wildcard-help').hidden = detectedLocalhost;
  updatePreview();
  function showError(name, message) {
    const row = section(name);
    row.dataset.status = 'warning';
    row.open = true;
    row.querySelector('summary').scrollIntoView({block: 'start'});
    reviewButton.disabled = false;
    validationStatus.className = '';
    validationStatus.textContent = message;
  }

  reviewButton.addEventListener('click', async () => {
    if (reviewButton.disabled) return;
    const unsaved = wizard.querySelector('[data-unsaved]');
    if (unsaved) {
      showError(unsaved.dataset.section, 'Save your changes in this section before finishing setup.');
      return;
    }
    const body = new FormData(machineForm);
    body.delete('config');
    body.set('settings_editor', '1');
    body.set('_continue', '1');
    for (const [input, initial] of original) {
      if (input.disabled) continue;
      if (!input.checkValidity()) {
        const advanced = input.closest('.plugin-advanced');
        if (advanced) advanced.open = true;
        showError(input.closest('[data-section]').dataset.section, input.validationMessage);
        input.reportValidity();
        return;
      }
      const key = input.dataset.configKey;
      if (!['BASE_URL', 'SERVER_SECURITY_MODE', 'PUBLIC_ADD_VIEW', 'PERMISSIONS'].includes(key) && initial === inputValue(input)) continue;
      body.append('settings_changed', key);
      body.set(input.name, input === baseUrlInput ? currentPreview.baseUrls : inputValue(input));
    }
    reviewButton.disabled = true;
    validationStatus.className = 'is-saving';
    validationStatus.textContent = 'Saving…';
    let saving = 'persona';
    try {
      // Init creates the persona before setup. Its own visibility takes
      // precedence over Machine defaults, including on the very first Add.
      const persona = section('persona').querySelector('iframe');
      const url = persona.dataset.src;
      const doc = persona.src ? persona.contentDocument : await parse(await fetch(url));
      const form = doc.querySelector('#persona_form');
      if (!form || (persona.src && !form.querySelector('[name=settings_editor]'))) {
        showError('persona', 'Wait for the persona settings to load.');
        return;
      }
      if (persona.src) {
        if (!form.checkValidity()) {
          showError('persona', 'Check the highlighted persona settings.');
          form.reportValidity();
          return;
        }
        // Let the Persona editor collect the keys changed by its widgets.
        form.requestSubmit();
      } else {
        form.querySelector('#plugin-settings').remove();
      }
      const values = new FormData(form);
      // One-time imports change browser state even without any setting edits.
      const importing = values.get('import_discovered_profile') || values.get('import_source')?.trim();
      if (importing || values.has('settings_changed') || (!permissionsInput.disabled && values.get('permissions') !== permissionsInput.value)) {
        if (!permissionsInput.disabled) values.set('permissions', permissionsInput.value);
        values.set('settings_editor', '1');
        values.set('_continue', '1');
        await saveForm(url, values, '#persona_form');
      }
      saving = 'auth';
      await saveForm(machineUrl, body, '#machine_form');
      window.location.assign('/admin/');
    } catch (error) {
      showError(saving, error.message);
      reviewButton.disabled = false;
    }
  });

  async function saveForm(url, body, selector) {
    const response = await fetch(url, {method: 'POST', body});
    const doc = await parse(response);
    if (!response.ok || !response.redirected || !doc.querySelector(selector)) {
      throw Error(doc.querySelector('.errorlist')?.textContent.trim() || 'Could not save settings. Check the form and try again.');
    }
  }
})();
