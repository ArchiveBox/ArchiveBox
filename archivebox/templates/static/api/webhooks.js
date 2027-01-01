(() => {
  "use strict";
  const root = document.getElementById("webhooks");
  const initial = JSON.parse(
    document.getElementById("webhook-editor-data").textContent,
  );
  const baseURL = root.dataset.url;
  const models = initial.models.map((m) => [m.name, m.emoji, m.ref]);
  const eventsFor = (ref) => {
    const events = initial.models.find((m) => m.ref === ref)?.events || [];
    const selected = current?.ref === ref ? current.signal : null;
    return selected && !events.some((e) => e.key === selected)
      ? [
          ...events,
          {
            key: selected,
            label: initial.signal_labels[selected] || selected,
            icon: "bolt",
            color: "#597bab",
          },
        ]
      : events;
  };

  const folders = new Map(initial.folders.map((item) => [item.id, item]));
  const types = {
    disable_plugin: "Disable plugin",
    enable_plugin: "Enable plugin",
    set_config: "Set configuration",
    append_config: "Append to configuration",
    add_tags: "Add tags",
    remove_tags: "Remove tags",
    move_folder: "Move to folder",
    visibility: "Set visibility",
    set_depth: "Set crawl depth",
    seal_snapshot: "Seal snapshot",
    new_crawl: "Start a new crawl",
    http_request: "Send HTTP request",
    python: "Run a Python snippet",
    shell: "Run a shell command",
  };
  let hooks = initial.hooks.map(editorWebhook),
    current = null;
  async function post(path, data, signal) {
    const response = await fetch(baseURL + path, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-CSRFToken": root.querySelector('[name="csrfmiddlewaretoken"]').value,
      },
      body: JSON.stringify(data),
      signal,
    });
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw Error(error.error || "Could not save rule");
    }
    return response.json();
  }
  // Only presentation fields differ from stored actions. This conversion is the
  // inverse of outboundWebhookData; no UI preset or extra delivery type is stored.
  function editorWebhook(hook) {
    const search = hook.actions[0]?.type === "search" ? hook.actions[0] : null;
    return {
      ...hook,
      query: search?.query || "",
      actions: hook.actions.slice(search ? 1 : 0).flatMap((action) => {
        const { type } = action;
        if (type === "disable_plugins" || type === "enable_plugins")
          return action[type].map((value) => ({
            type: type.slice(0, -1),
            value,
          }));
        if (type === "config_overrides")
          return Object.entries(action.config_overrides).map(
            ([key, value]) => ({
              type: action.append ? "append_config" : "set_config",
              key,
              value:
                typeof value === "object"
                  ? JSON.stringify(value)
                  : String(value),
            }),
          );
        if (type === "seal_snapshot") return [{type}];
        if (type === "new_crawl")
          return [{type, value: action.tags || "", url: action.url || "", max_depth: action.max_depth ?? "", only_new: action.only_new ?? ""}];
        if (type === "max_depth")
          return [{ type: "set_depth", value: String(action.max_depth) }];
        if (type === "permissions")
          return [{ type: "visibility", value: action.permissions }];
        if (type === "folder")
          return [{ type: "move_folder", value: action.folder_id || "" }];
        if (type === "python") return [{ type, value: action.code }];
        if (type === "shell") return [{ type, value: action.command }];
        if (type === "http_request")
          return [
            {
              type,
              method: action.method || "POST",
              value: action.endpoint,
              headers: JSON.stringify(action.headers || {}),
              body: action.body,
            },
          ];
        return [{ type, value: action[type] }];
      }),
    };
  }
  const $ = (id) => document.getElementById(id);
  const icons = (name) =>
    '<svg class="icon" aria-hidden="true"><use href="#' + esc(name) + '"/></svg>';
  const esc = (value) =>
    String(value ?? "").replace(
      /[&<>"']/g,
      (c) =>
        ({
          "&": "&amp;",
          "<": "&lt;",
          ">": "&gt;",
          '"': "&quot;",
          "'": "&#39;",
        })[c],
    );
  const eventOf = (h) =>
    eventsFor(h.ref).find((e) => e.key === h.signal) || {
      key: h.signal,
      label: initial.signal_labels[h.signal] || h.signal,
    };
  const folderOf = (h) =>
    eventOf(h).membership
      ? (h.folder_id === "*" ? anyFolder : folders.get(h.folder_id))
      : undefined;
  const relationshipsFor = (ref) =>
    initial.models.find((m) => m.ref === ref)?.relationships || [];
  const anyFolder = { id: "*", name: "Any folder" };
  const anyTag = { id: "*", name: "Any tag" };
  const anyRelationship = { id: "*", name: "Any relationship (*)" };
  const modelName = (ref) => models.find((m) => m[2] === ref)?.[0] || ref;
  const modelIcon = (ref) => models.find((m) => m[2] === ref)?.[1] || "";

  function setDirty() {
    $("save-state").textContent = "Unsaved";
    schedulePreview();
  }
  function toast(text) {
    $("toast").textContent = text;
    $("toast").hidden = false;
    clearTimeout(window.toastTimer);
    window.toastTimer = setTimeout(() => ($("toast").hidden = true), 2400);
  }
  const pluginLabel = (hook) => hook.plugin || (hook.is_default ? "Defaults" : "");
  function ruleName(hook) {
    // Some rule names include their own symbol. Keep it separate from the
    // text so the gap is the same as for icons supplied by plugins.
    const prefix = hook.name.match(/^(\p{Symbol}\uFE0F?)\s+/u);
    const plugin = hook.plugin && $("rule-plugin-" + hook.plugin).content.querySelector(".abx-plugin-icon");
    const icon = prefix ? esc(prefix[1]) : plugin?.outerHTML || icons("bolt");
    return `<span class="rule-name"><span aria-hidden="true">${icon}</span><span>${esc(hook.name.slice(prefix?.[0].length || 0))}</span></span>`;
  }
  function renderList() {
    const term = $("search").value.toLowerCase();
    const visible = hooks.filter(
      (h) =>
        `${h.name} ${pluginLabel(h)}`.toLowerCase().includes(term) &&
        ($("filter").value === "all" ||
          h.actions.some((a) => a.type === "http_request")),
    );
    // Sort the filtered copy so clearing the sort restores the original
    // rule order. Unowned rows stay last in either direction.
    const order = $("sort-plugin").closest("th").ariaSort;
    if (order !== "none") {
      visible.sort((a, b) => {
        const left = pluginLabel(a), right = pluginLabel(b);
        if (!left || !right) return Number(!!right) - Number(!!left);
        return left.localeCompare(right) * (order === "ascending" ? 1 : -1);
      });
    }
    $("hook-rows").innerHTML = visible
      .map((h) => {
        const e = eventOf(h),
          f = folderOf(h),
          tag = e.tag && (h.tag_id === "*" ? anyTag.name : h.tag_name),
          relationship = e.relationship && [anyRelationship, ...relationshipsFor(h.ref)].find((item) => item.id === h.relationship);
        return `<tr data-id="${esc(h.id)}" class="${
          current?.id === h.id ? "selected" : ""
        }"><td><button class="switch row-switch" role="switch" aria-label="Enable ${esc(
          h.name,
        )}" aria-checked="${esc(h.enabled)}" data-id="${esc(
          h.id,
        )}"></button></td><td><button class="webhook-name" style="border:0;background:none;padding:0;text-align:left;font:inherit;font-weight:550">${ruleName(h)}</button><span class="scope-label"><span aria-hidden="true">${esc(modelIcon(h.ref))}</span>${esc(modelName(h.ref))}${
          f
            ? icons("folder") + esc(f.name)
            : tag || relationship
              ? icons("plus") + esc(tag || relationship.name)
              : ""
        }</span></td><td class="plugin-column">${
          h.plugin ? $("rule-plugin-" + h.plugin).innerHTML : h.is_default ? $("rule-default").innerHTML : ""
        }</td><td class="event-cell">${esc(e.label)}</td><td class="delivery-column delivery">${
          h.actions.length
        } action${h.actions.length === 1 ? "" : "s"}${
          h.actions.some((a) => a.type === "http_request") ? " · HTTP" : ""
        }</td><td><button class="icon-btn" aria-label="Edit ${esc(
          h.name,
        )}">${icons("external")}</button></td></tr>`;
      })
      .join("");
    $("total").textContent = hooks.length;
    // Keep the overall count visible even when the Webhooks shortcut matches no rules.
    const filtered = visible.length !== hooks.length;
    $("row-count").textContent =
      (filtered ? visible.length + " of " : "") + hooks.length + (hooks.length === 1 ? " rule" : " rules");
    $("enabled-count").textContent =
      hooks.filter((h) => h.enabled).length + (filtered ? " enabled overall" : " enabled");
    $("rules-empty").hidden = visible.length > 0;
    if (!visible.length) {
      $("rules-empty-message").textContent = term ? "No matching rules" :
        $("filter").value === "http" ? "No rules send HTTP requests." : "No rules yet";
      $("show-all-rules").hidden = !term && $("filter").value === "all";
    }
  }
  function renderTimeline() {
    $("event-timeline").innerHTML = eventsFor(current.ref)
      .filter((e) => !e.legacy || e.key === current.signal)
      .map(
        (e) =>
          `<label class="event-option ${
            e.section ? "section-start" : ""
          }" style="--event-color:${
            esc(e.color)
          }"><input type="radio" name="event" value="${esc(e.key)}" ${
            current.signal === e.key ? "checked" : ""
          }><span class="event-icon">${icons(e.icon)}</span><span>${
            esc(e.label)
          }</span>${
            e.blocking ? '<span class="event-note">Blocking</span>' : ""
          }</label>`,
      )
      .join("");
  }
  function canSearch(hook) {
    return modelName(hook.ref) === "Snapshot" && ["BEFORE_CAPTURE", "UPDATE", "CAPTURE_COMPLETED", "PERIODIC"].includes(hook.signal);
  }
  function fillScope() {
    const e = eventOf(current);
    $("match-fields").hidden = !canSearch(current);
    const beforeCapture = current.signal === "BEFORE_CAPTURE" && modelName(current.ref) === "Snapshot";
    $("match-fields").querySelector("label").textContent = beforeCapture
      ? "Previous snapshots of this URL"
      : "Snapshot search";
    const input = $("match-query");
    input.value = current.query || "";
    input.dispatchEvent(new Event("search:load"));
    const previous = window.jQuery($("scope"));
    if (previous.data("select2")) previous.select2("destroy");
    // Each event owns its control. A pending folder lookup from a previous
    // event must never replace a new tag or relationship selection.
    const scope = document.createElement("select");
    scope.id = "scope";
    scope.onchange = changeScope;
    $("scope-control").replaceChildren(scope);
    $("scope-field").hidden = !e.membership && !e.tag && !e.relationship;
    $("scope-label").textContent = e.membership ? "Folder" : e.tag ? "Tag" : "Relationship";
    if (e.membership) {
      scope.dataset.picker = "/api/v1/core/folders/autocomplete/";
      scope.dataset.pickerLabel = "Find a folder";
      const placeholder = new Option("Choose a folder", "", true, true);
      placeholder.disabled = true;
      scope.add(placeholder);
      const wildcard = new Option(anyFolder.name, anyFolder.id);
      wildcard.dataset.pickerFixed = "";
      scope.add(wildcard);
      const selected = folderOf(current);
      if (selected) window.RecordPicker.selectChoice(scope, selected.id, selected.name);
      window.RecordPicker.mount(scope);
    } else if (e.tag) {
      const selected = current.tag_id === "*" ? anyTag : { id: current.tag_id, name: current.tag_name };
      scope.add(new Option("", ""));
      if (selected?.id) scope.add(new Option(selected.name, selected.id, true, true));
      let cursor;
      window.jQuery(scope).select2({
        width: "100%",
        placeholder: "Choose a tag",
        ajax: {
          delay: 150,
          data: (params) => ({ term: params.term, page: params.page, after: params.page > 1 ? cursor : "" }),
          transport(params, success, failure) {
            const term = params.data.term || "";
            const controller = new AbortController();
            const lookup = window.RecordPicker.lookup("/api/v1/core/tags/autocomplete/");
            lookup(term, controller.signal, params.data.after)
              .then(({ choices, next }) => {
                cursor = next;
                const matching = params.data.page > 1 || !anyTag.name.toLowerCase().includes(term.toLowerCase())
                  ? choices : [anyTag, ...choices];
                success({
                  results: matching.map((item) => ({ id: item.id, text: item.name })),
                  pagination: { more: Boolean(next) },
                });
              })
              .catch((error) => {
                if (error.name !== "AbortError") failure(error);
              });
            return controller;
          },
        },
      });
    } else if (e.relationship) {
      for (const item of [anyRelationship, ...relationshipsFor(current.ref)]) {
        scope.add(new Option(item.name, item.id));
      }
      scope.value = current.relationship || "*";
    }
    $("open-scope").hidden = !e.membership;
    $("open-scope").disabled = !current.folder_id || current.folder_id === "*";
  }
  function selectHTML(options, value, label, cls = "") {
    return (
      `<select class="${esc(cls)}" aria-label="${esc(label)}">` +
      options
        .map(
          ([v, l]) =>
            `<option value="${esc(v)}" ${
              String(v) === String(value) ? "selected" : ""
            }>${esc(l)}</option>`,
        )
        .join("") +
      "</select>"
    );
  }
  function authenticationFields() {
    return `<details class="http-auth"><summary>Authentication</summary><label>Authorization<input type="password" class="http-auth-token" autocomplete="new-password" aria-label="Authorization" placeholder="${current.has_auth_token ? "Saved token" : "Bearer …"}" value="${esc(current.auth_token || "")}"></label>${current.has_auth_token ? `<label><input type="checkbox" class="clear-auth-token" ${current.clear_auth_token ? "checked" : ""}>Clear saved token</label>` : ""}</details>`;
  }
  function actionFields(a) {
    if (a.type === "seal_snapshot") return "";
    if (a.type === "new_crawl")
      return '<div style="display:grid;gap:7px;width:100%">' +
        `<input type="text" class="crawl-url" aria-label="Crawl URL" placeholder="Original URL" value="${esc(a.url)}">` +
        selectHTML([["", "Original depth"], ...[0, 1, 2, 3, 4].map(x => [x, "Depth " + x])], a.max_depth ?? "", "Maximum crawl depth", "crawl-depth") +
        selectHTML([["", "Original URL settings"], ["true", "Only new URLs"], ["false", "All URLs"]], a.only_new ?? "", "URLs to crawl", "crawl-only-new") +
        '<div data-tag-editor></div></div>';
    if (a.type === "python" || a.type === "shell") return snippetFields(a);
    if (a.preset === "archivebox") return apiFields(a) + authenticationFields();
    if (a.type === "http_request")
      return (
        selectHTML(
          ["POST", "PUT", "PATCH", "DELETE", "GET"].map((x) => [x, x]),
          a.method || "POST",
          "HTTP method",
          "http-method",
        ) +
        `<input type="url" aria-label="Request URL" placeholder="https://…" value="${esc(
          a.value,
        )}"><details><summary>Headers</summary><textarea aria-label="Request headers" class="http-headers mono" rows="2">${esc(
          a.headers || "{}",
        )}</textarea></details><details><summary>Body</summary><textarea aria-label="Request body" class="http-body mono" rows="3">${esc(a.body === undefined || a.body === null ? "" : JSON.stringify(a.body, null, 2))}</textarea></details>` +
        authenticationFields()
      );
    if (a.type === "set_config" || a.type === "append_config") {
      const fields = a.type === "append_config" ? initial.append_fields : initial.config_fields;
      const key = selectHTML(fields.map((x) => [x, x]), a.key, "Configuration key", "config-key");
      // Single-line inputs silently strip newlines when the editor reopens.
      if (initial.append_fields.includes(a.key))
        return `<div style="display:grid;gap:7px;width:100%">${key}<textarea class="mono" rows="4" spellcheck="false" aria-label="Configuration value">${esc(a.value)}</textarea></div>`;
      return key + `<input aria-label="Configuration value" value="${esc(a.value)}">`;
    }
    if (a.type.endsWith("_plugin"))
      return selectHTML(
        initial.plugins.map((x) => [x, x === "ytdlp" ? "yt-dlp" : x]),
        a.value,
        "Plugin",
      );
    if (a.type === "visibility")
      return selectHTML(
        ["private", "unlisted", "public"].map((x) => [x, x]),
        a.value,
        "Visibility",
      );
    if (a.type === "move_folder")
      return '<select data-picker="/api/v1/core/folders/autocomplete/" data-picker-label="Find a folder" data-picker-destination="true" aria-label="Destination folder">' +
        '<option value="">No folder</option>' +
        (a.value ? `<option value="${esc(a.value)}" selected>${esc(folders.get(a.value)?.name || "Unavailable folder")}</option>` : "") +
        '</select>';
    if (a.type === "set_depth")
      return selectHTML(
        [0, 1, 2, 3, 4].map((x) => [x, x]),
        a.value,
        "Maximum crawl depth",
      );
    return '<div data-tag-editor></div>';
  }
  // Universal actions remain available for every model; typed actions edit existing
  // Snapshot/Crawl config and fields through the same app functions as their APIs.
  function availableActions() {
    return Object.entries(types).filter(
      ([key]) =>
        ["http_request", "python", "shell"].includes(key) ||
        (current.signal !== "DELETE" &&
          ((modelName(current.ref) === "Snapshot" && key !== "set_depth") ||
            (modelName(current.ref) === "Crawl" &&
              [
                "set_config",
                "append_config",
                "set_depth",
                "disable_plugin",
                "enable_plugin",
              ].includes(key)))),
    );
  }
  function keepAvailableActions() {
    const available = new Set(availableActions().map(([key]) => key));
    current.actions = current.actions.filter((action) =>
      available.has(action.type),
    );
  }
  const tagEditors = new WeakMap();
  let tagEditorSequence = 0;
  function mountTagEditor(action, placeholder) {
    let editor = tagEditors.get(action);
    if (!editor) {
      const id = `webhook_action_tags_${++tagEditorSequence}`;
      const wrapper = document.createElement("div");
      wrapper.innerHTML = initial.tag_editor.replaceAll("webhook_action_tags_TOKEN", id);
      editor = {wrapper, id};
      tagEditors.set(action, editor);
      placeholder.replaceWith(wrapper);
      // This script is emitted by TagEditorWidget, never built from tag values.
      // Inserting HTML alone does not initialize its existing widget handlers.
      for (const original of wrapper.querySelectorAll("script")) {
        const script = document.createElement("script");
        script.textContent = original.textContent;
        original.replaceWith(script);
      }
      wrapper.querySelector('input[type="hidden"]').value = action.value || "";
      window[`setTags_${id}`](action.value || "", {skipHiddenUpdate: true});
      wrapper.querySelector(".tag-inline-input").setAttribute("aria-label", "Tags");
    } else {
      // Keep the live widget (including pending text) when actions move or rerender.
      placeholder.replaceWith(editor.wrapper);
    }
  }
  function flushActionTags() {
    for (const input of $("actions").querySelectorAll(".tag-inline-input")) {
      if (input.value.trim()) input.dispatchEvent(new KeyboardEvent("keydown", {key: "Enter", bubbles: true, cancelable: true}));
    }
  }
  function renderActions() {
    const available = availableActions();
    available.push(["archivebox_api", "Call another ArchiveBox API..."]);
    $("add-action").innerHTML =
      '<option value="">＋ Add action…</option>' +
      available.map(([k, l]) => `<option value="${k}">${l}</option>`).join("");
    $("actions").innerHTML = current.actions
      .map(
        (a, i) =>
          `<div class="action-row" data-index="${i}"><div class="action-top"><span class="action-number">${
            i + 1
          }</span><span class="action-type">${
            a.preset === "archivebox"
              ? "Call another ArchiveBox API..."
              : types[a.type]
          }</span><button class="icon-btn" data-move="-1" aria-label="Move action ${
            i + 1
          } up" ${!i ? "disabled" : ""}>${icons(
            "up",
          )}</button><button class="icon-btn" data-move="1" aria-label="Move action ${
            i + 1
          } down" ${i === current.actions.length - 1 ? "disabled" : ""}>${icons(
            "down",
          )}</button><button class="icon-btn danger" data-remove aria-label="Remove action ${
            i + 1
          }">${icons("close")}</button></div><div class="action-inputs ${
            ["python", "shell"].includes(a.type)
              ? "snippet-action"
              : a.preset === "archivebox"
                ? "api-action"
                : a.type === "http_request"
                  ? "http-action"
                  : ""
          }">${actionFields(a)}</div></div>`,
      )
      .join("");
    for (const row of $("actions").querySelectorAll(".action-row")) {
      const placeholder = row.querySelector("[data-tag-editor]");
      if (placeholder) mountTagEditor(current.actions[Number(row.dataset.index)], placeholder);
    }
    window.RecordPicker.initialize($("actions"));
    $("action-count").textContent = current.actions.length;
    $("keep-last-response-option").hidden = !current.actions.some((action) => action.type === "http_request");
    $("keep-last-response").checked = !!current.keep_last_response;
  }
  async function openEditor(id) {
    current = structuredClone(
      hooks.find((h) => h.id === id) || {
        id: null,
        name: "",
        ref: "archivebox.core.models.Snapshot",
        signal: "CREATE",
        folder_id: "",
        enabled: true,
        actions: [],
      },
    );
    $("editor").hidden = false;
    $("delete-hook").hidden = !current.id;
    $("process-logs").hidden = !current.id;
    $("process-logs").href = processLogsURL(current.id);
    $("workspace").classList.remove("full");
    $("editor-title").textContent = hooks.some((h) => h.id === id)
      ? "Edit rule"
      : "New rule";
    $("name").value = current.name;
    $("object-type").value = current.ref;
    $("enabled").setAttribute("aria-checked", current.enabled);
    $("stop").checked = !!current.stop_processing;
    $("stop-on-failure").checked = current.stop_on_failure !== false;
    $("save-state").textContent = "";
    $("preview").hidden = true;
    renderTimeline();
    fillScope();
    renderActions();
    renderList();
    document.querySelector(".editor-body").scrollTop = 0;
    schedulePreview(true);
  }
  function closeEditor() {
    $("editor").hidden = true;
    $("workspace").classList.add("full");
    current = null;
    clearTimeout(previewTimer);
    previewRequest?.abort();
    renderList();
  }
  $("object-type").innerHTML = models
    .map(
      ([name, emoji, ref]) =>
        `<option value="${esc(ref)}">${esc(emoji)} ${esc(name)}</option>`,
    )
    .join("");
  $("event-rows").innerHTML = models
    .flatMap(([model, emoji, ref]) =>
      eventsFor(ref).filter((e) => !e.legacy).map(
        (e) =>
          `<tr><td>${icons(e.icon)} ${
            esc(e.label)
          }</td><td>${esc(emoji)} ${esc(model)}</td><td>${
            e.key === "PERIODIC" ? "Periodic" : e.blocking
              ? "Blocking"
              : e.membership || e.tag
                ? "On membership change"
                : "After event"
          }</td></tr>`,
      ),
    )
    .join("");
  $("hook-rows").onclick = async (e) => {
    if (e.target.closest("a")) return;
    const toggle = e.target.closest(".row-switch");
    if (toggle) {
      const h = hooks.find((h) => h.id === toggle.dataset.id);
      h.enabled = !h.enabled;
      if (current?.id === h.id) {
        current.enabled = h.enabled;
        $("enabled").setAttribute("aria-checked", h.enabled);
      }
      try {
        await post("save/", outboundWebhookData(h));
      } catch (error) {
        h.enabled = !h.enabled;
        toast(error.message);
      }
      renderList();
      return;
    }
    const row = e.target.closest("tr[data-id]");
    if (row) openEditor(row.dataset.id);
  };
  $("sort-plugin").onclick = (event) => {
    const column = event.currentTarget.closest("th");
    column.ariaSort = { none: "ascending", ascending: "descending", descending: "none" }[column.ariaSort];
    renderList();
  };
  $("search").oninput = renderList;
  $("filter").onchange = () => {
    const url = new URL(location.href);
    if ($("filter").value === "http") url.searchParams.set("filter", "http");
    else url.searchParams.delete("filter");
    history.replaceState(null, "", url);
    renderList();
  };
  $("show-all-rules").onclick = () => {
    $("search").value = "";
    $("filter").value = "all";
    $("filter").onchange();
    $("search").focus();
  };
  $("new-hook").onclick = () => openEditor(null);
  $("close-editor").onclick = closeEditor;
  $("name").oninput = () => {
    current.name = $("name").value;
    $("name").setCustomValidity("");
    setDirty();
  };
  $("enabled").onclick = () => {
    current.enabled = !current.enabled;
    $("enabled").setAttribute("aria-checked", current.enabled);
    setDirty();
  };
  $("match-query").oninput = (e) => {
    current.query = e.target.value;
    setDirty();
  };
  $("object-type").onchange = () => {
    current.ref = $("object-type").value;
    current.query = "";
    current.signal = "CREATE";
    current.folder_id = "";
    current.tag_id = null;
    current.tag_name = null;
    current.relationship = "";
    keepAvailableActions();
    renderTimeline();
    fillScope();
    renderActions();
    setDirty();
  };
  $("event-timeline").onchange = (e) => {
    current.signal = e.target.value;
    keepAvailableActions();
    renderTimeline();
    fillScope();
    renderActions();
    setDirty();
  };
  function changeScope() {
    if (eventOf(current).membership) {
      current.folder_id = $("scope").value;
      rememberFolder($("scope"));
      $("open-scope").disabled = !current.folder_id || current.folder_id === "*";
    } else if (eventOf(current).tag) {
      const value = $("scope").value;
      current.tag_id = value === "*" ? value : Number(value) || null;
      current.tag_name = $("scope").selectedOptions[0]?.textContent || null;
    } else if (eventOf(current).relationship) {
      current.relationship = $("scope").value;
    }
    setDirty();
  }
  $("stop").onchange = () => {
    current.stop_processing = $("stop").checked;
    setDirty();
  };
  $("stop-on-failure").onchange = () => {
    current.stop_on_failure = $("stop-on-failure").checked;
    setDirty();
  };
  $("keep-last-response").onchange = () => {
    current.keep_last_response = $("keep-last-response").checked;
    setDirty();
  };
  function rememberFolder(select) {
    const id = select.value;
    if (id && id !== "*") folders.set(id, { id, name: select.selectedOptions[0].textContent });
  }
  $("actions").onchange = (e) => {
    if (!e.target.matches('[data-picker="/api/v1/core/folders/autocomplete/"]')) return;
    rememberFolder(e.target);
    current.actions[Number(e.target.closest(".action-row").dataset.index)].value = e.target.value;
    setDirty();
  };
  $("actions").oninput = (e) => {
    if (e.target.matches(".record-picker input")) return;
    const row = e.target.closest(".action-row");
    if (!row) return;
    const a = current.actions[Number(row.dataset.index)];
    if (e.target.classList.contains("tag-inline-input")) {
      setDirty();
      return;
    }
    if (e.target.classList.contains("http-auth-token")) {
      current.auth_token = e.target.value;
      setDirty();
      return;
    }
    if (e.target.classList.contains("clear-auth-token")) {
      current.clear_auth_token = e.target.checked;
      setDirty();
      return;
    }
    if (e.target.classList.contains("snippet-source")) {
      a.value = e.target.value;
      e.target.previousElementSibling.querySelector("code").innerHTML =
        highlighted(a.value);
      syncCodeEditor(e.target);
      setDirty();
      return;
    }
    if (e.target.classList.contains("api-operation")) {
      configureOperation(a, e.target.value);
      renderActions();
      setDirty();
      return;
    }
    if (e.target.dataset.apiField) {
      a.args ??= {};
      a.args[e.target.dataset.apiField] = e.target.value;
      setDirty();
      return;
    }
    if (e.target.classList.contains("crawl-depth")) a.max_depth = e.target.value;
    else if (e.target.classList.contains("crawl-url")) a.url = e.target.value;
    else if (e.target.classList.contains("crawl-only-new")) a.only_new = e.target.value;
    else if (e.target.classList.contains("config-key")) {
      const changeInput = initial.append_fields.includes(a.key) !== initial.append_fields.includes(e.target.value);
      a.key = e.target.value;
      if (changeInput) {
        if (!initial.append_fields.includes(a.key)) a.value = a.value.replace(/\r?\n/g, " ");
        renderActions();
      }
    } else if (e.target.classList.contains("http-method"))
      a.method = e.target.value;
    else if (e.target.classList.contains("http-headers"))
      a.headers = e.target.value;
    else if (e.target.classList.contains("http-body"))
      a.bodyText = e.target.value;
    else a.value = e.target.value;
    setDirty();
  };
  $("actions").onclick = (e) => {
    const button = e.target.closest("button[data-remove], button[data-move]");
    if (!button) return;
    const i = Number(button.closest(".action-row").dataset.index);
    if (button.hasAttribute("data-remove")) current.actions.splice(i, 1);
    else {
      const j = i + Number(button.dataset.move);
      [current.actions[i], current.actions[j]] = [
        current.actions[j],
        current.actions[i],
      ];
    }
    renderActions();
    setDirty();
  };
  $("add-action").onchange = () => {
    const type = $("add-action").value;
    if (!type) return;
    if (type === "python" || type === "shell") {
      current.actions.push({ type, value: snippetDefaults[type] });
      renderActions();
      setDirty();
      return;
    }
    if (type === "archivebox_api") {
      current.actions.push({
        type: "http_request",
        preset: "archivebox",
        operation: "",
        args: {},
        method: "POST",
        value: "",
      });
      renderActions();
      setDirty();
      return;
    }
    current.actions.push({
      type,
      key: type === "set_config" ? "YTDLP_MAX_SIZE" : type === "append_config" ? initial.append_fields[0] : undefined,
      method: "POST",
      headers: "{}",
      value: type.endsWith("_plugin")
        ? "ytdlp"
        : type === "set_depth"
          ? "1"
          : type === "visibility"
            ? "private"
            : "",
    });
    renderActions();
    setDirty();
  };
  function validSearch() {
    if (current.signal !== "PERIODIC" || current.query?.trim()) return true;
    const field = $("match-fields");
    field.querySelector(".query").focus();
    field.querySelector(".feedback").textContent = "Enter a snapshot search.";
    return false;
  }
  $("save").onclick = () => saveRule(false);
  $("save-options").onchange = (event) => {
    const run = event.target.value === "run";
    event.target.value = "";
    saveRule(run);
  };
  async function saveRule(run) {
    if (!validSearch()) return;
    $("save").disabled = $("save-options").disabled = true;
    try {
      const response = await post("save/", outboundWebhookData(current));
      const saved = editorWebhook(response.hook),
        i = hooks.findIndex((h) => h.id === saved.id);
      if (i < 0) hooks.push(saved);
      else hooks[i] = saved;
      current.id = saved.id;
      current.has_auth_token = saved.has_auth_token;
      current.auth_token = "";
      current.clear_auth_token = false;
      renderActions();
      $("delete-hook").hidden = false;
      $("process-logs").hidden = false;
      $("process-logs").href = processLogsURL(saved.id);
      $("editor-title").textContent = "Edit rule";
      $("save-state").textContent = "Saved";
      renderList();
      renderActivity();
      toast("Rule saved");
      history.replaceState(null, "", baseURL + "?rule=" + current.id);
      if (run) {
        // Bind the run to the saved revision, even when another editor is open.
        await post("run/", { id: saved.id, updated: saved.updated });
        document.querySelector('[data-tab="activity"]').click();
      } else {
        schedulePreview(true);
      }
    } catch (error) {
      toast(error.message);
    } finally {
      $("save").disabled = $("save-options").disabled = false;
    }
  }
  $("delete-hook").onclick = async () => {
    if (!current?.id || !confirm("Delete this rule?")) return;
    try {
      await post(current.id + "/delete/", {});
      hooks = hooks.filter((h) => h.id !== current.id);
      closeEditor();
      renderActivity();
      toast("Rule deleted");
    } catch (error) {
      toast(error.message);
    }
  };
  $("open-scope").onclick = () => {
    if (eventOf(current).membership && current.folder_id && current.folder_id !== "*")
      window.open(
        "/admin/core/snapshot/?folder=" + encodeURIComponent(current.folder_id),
        "_blank",
        "noopener",
      );
  };
  let previewTimer, previewRequest;
  function schedulePreview(immediate = false) {
    clearTimeout(previewTimer);
    previewRequest?.abort();
    const available = eventOf(current).can_run;
    const options = $("save-options");
    $("save").hidden = !!available;
    options.hidden = !available;
    options.options[1].text = current.enabled ? "Match new records going forward" : "Save disabled rule";
    options.options[2].text = current.enabled ? "Also apply to all existing records" : "Apply to existing records only";
    $("preview").hidden = !available || !current.actions.length;
    if ($("preview").hidden) return;
    $("match-count").textContent = "…";
    $("preview-content").replaceChildren();
    previewTimer = setTimeout(refreshPreview, immediate ? 0 : 250);
  }
  async function refreshPreview() {
    previewRequest = new AbortController();
    const { signal } = previewRequest;
    try {
      // Preview must never commit a partially typed tag in the editor.
      const response = await post("preview/", outboundWebhookData({ ...current }), signal);
      if (signal.aborted) return;
      const total = response.count.toLocaleString() + (response.complete ? "" : "+");
      $("match-count").textContent = !response.complete && !response.count ? "" :
        total + (response.complete && response.count === 1 ? " match" : " matches");
      const output = (obj) => {
        const rendered = obj.actions.filter((a) => ["http_request", "new_crawl"].includes(a.type));
        return current.actions.map((action) => {
          if (action.type === "new_crawl") return actionSummary({...action, url: rendered.shift().url});
          if (action.type !== "http_request") return actionSummary(action);
          const request = rendered.shift();
          return request.method + " " + request.endpoint + (request.body == null ? "" : "\n" + JSON.stringify(request.body, null, 2));
        }).join("\n");
      };
      $("preview-content").innerHTML = response.objects.length
        ? `<table><thead><tr><th>${esc(modelName(current.ref))}</th><th>Planned actions</th></tr></thead><tbody>` +
          response.objects
            .map(
              (obj) =>
                `<tr><td>${esc(obj.label)}<details><summary>Event input</summary><pre>${esc(JSON.stringify(obj.payload, null, 2))}</pre></details></td><td class="preview-output">${esc(output(obj)).replace(/\n/g, "<br>")}</td></tr>`,
            )
            .join("") +
          "</tbody></table>"
        : '<div class="empty">' + (response.complete ? "No matches" : "Preview timed out") + '</div>';
      if (new URLSearchParams(location.search).has("preview"))
        $("preview").scrollIntoView({ block: "nearest" });
    } catch (error) {
      if (signal.aborted) return;
      $("match-count").textContent = "";
      $("preview-content").textContent = error.message;
    }
  }

  let refreshTimer;
  async function refreshRuns() {
    clearTimeout(refreshTimer);
    if ($("activity").hidden) return;
    try {
      const response = await fetch(baseURL + "runs/");
      if (!response.ok) throw Error("Could not load activity");
      const runs = (await response.json()).runs;
      const root = $("rule-runs");
      root.hidden = runs.length === 0;
      if (runs.length) $("activity-empty").hidden = true;
      root.innerHTML = runs.map((r) => {
        const controls = r.status === "running" ? ["Pause", "Cancel"]
          : r.status === "paused" && !r.error ? ["Resume", "Cancel"] : [];
        const result = " · " + r.succeeded.toLocaleString() + " succeeded · " + r.failed.toLocaleString() + " failed";
        return `<div class="rule-run"><div><strong>${esc(r.name)}</strong> <span class="badge">${esc(r.status)}</span>
          <div class="small muted">${esc(new Date(r.started).toLocaleString())} · ${r.scanned.toLocaleString()} scanned · ${r.matched.toLocaleString()} matched${result}</div>
          ${r.error ? '<div class="small">' + esc(r.error) + '</div>' : ""}</div>
          ${controls.map(label => `<button class="btn" data-run="${esc(r.id)}" data-control="${label.toLowerCase()}">${label}</button>`).join("")}</div>`;
      }).join("");
      if (runs.some((r) => ["running", "pausing", "cancelling"].includes(r.status)))
        refreshTimer = setTimeout(refreshRuns, 1000);
    } catch (error) {
      toast(error.message);
    }
  }
  $("rule-runs").onclick = async (event) => {
    const button = event.target.closest("[data-run]");
    if (!button) return;
    button.disabled = true;
    try {
      await post("runs/" + button.dataset.run + "/", { action: button.dataset.control });
    } catch (error) {
      toast(error.message);
    }
    await refreshRuns();
  };
  function processLogsURL(id) {
    return (
      "/admin/machine/process/?worker_type=rule&q=" + encodeURIComponent(id)
    );
  }
  function renderActivity() {
    // Last delivery uses existing webhook fields; complete per-action history
    // is available through Process logs, without a second audit model.
    const activity = hooks
      .map((hook) => {
        const success =
          hook.last_success &&
          (!hook.last_failure || hook.last_success >= hook.last_failure);
        return {
          hook,
          time: success ? hook.last_success : hook.last_failure,
          success,
        };
      })
      .filter((row) => row.time)
      .sort((a, b) => b.time.localeCompare(a.time));
    $("activity-empty").hidden = activity.length > 0 || !$("rule-runs").hidden;
    $("activity-rows").innerHTML = activity
      .map(
        ({ hook, time, success }) =>
          `<tr><td class="small muted nowrap">${esc(new Date(time).toLocaleString())}</td><td>${ruleName(hook)}<div class="small muted">${esc(hook.num_uses_succeeded)} succeeded · ${esc(hook.num_uses_failed)} failed</div></td><td class="small">${esc(eventOf(hook).label)}</td><td><span class="badge">${success ? "Succeeded" : "Failed"}</span> <a class="icon-btn" href="${processLogsURL(hook.id)}" aria-label="Process logs for ${esc(hook.name)}" title="Process logs">${icons("external")}</a>${hook.last_response ? `<details><summary>Response</summary><pre>${esc(hook.last_response)}</pre></details>` : ""}</td></tr>`,
      )
      .join("");
  }
  document.querySelectorAll("[data-tab]").forEach(
    (b) =>
      (b.onclick = async () => {
        document
          .querySelectorAll("[data-tab]")
          .forEach((t) => t.setAttribute("aria-selected", t === b));
        ["subscriptions", "activity", "events"].forEach(
          (id) => ($(id).hidden = id !== b.dataset.tab),
        );
        closeEditor();
        if (b.dataset.tab === "activity") {
          refreshRuns();
          try {
            const response = await fetch(baseURL + "data/");
            if (!response.ok) throw Error("Could not load activity");
            const data = await response.json();
            hooks = data.hooks.map(editorWebhook);
            renderActivity();
          } catch (error) {
            toast(error.message);
          }
        }
      }),
  );
  function outboundWebhookData(webhook) {
    if (webhook === current) flushActionTags();
    const search = canSearch(webhook) && webhook.query?.trim()
      ? [{ type: "search", query: webhook.query.trim() }]
      : [];
    return {
      id: webhook.id,
      auth_token: webhook.auth_token || "",
      clear_auth_token: !!webhook.clear_auth_token,
      keep_last_response: !!webhook.keep_last_response,
      name: webhook.name,
      ref: webhook.ref,
      signal: webhook.signal,
      enabled: webhook.enabled,
      folder_id: eventOf(webhook).membership ? webhook.folder_id || null : null,
      tag_id: eventOf(webhook).tag ? webhook.tag_id || null : null,
      relationship: eventOf(webhook).relationship ? webhook.relationship || "*" : null,
      stop_processing: !!webhook.stop_processing,
      stop_on_failure: webhook.stop_on_failure !== false,
      actions: search.concat(webhook.actions.map((action) => {
        const { type, value } = action;
        if (type === "http_request") {
          const request = requestFor(action, true);
          return {
            type,
            method: request.method,
            endpoint: request.url,
            headers:
              typeof request.headers === "string"
                ? JSON.parse(request.headers)
                : request.headers,
            body: request.body ?? null,
          };
        }
        // Persist native configuration and model fields, not the editor's value/key.
        if (type === "seal_snapshot") return {type};
        if (type === "new_crawl") {
          const crawl = {type};
          if (action.url?.trim()) crawl.url = action.url.trim();
          if (value) crawl.tags = value;
          if ((action.max_depth ?? "") !== "") crawl.max_depth = Number(action.max_depth);
          if ((action.only_new ?? "") !== "") crawl.only_new = String(action.only_new) === "true";
          return crawl;
        }
        if (type === "disable_plugin")
          return { type: "disable_plugins", disable_plugins: [value] };
        if (type === "enable_plugin")
          return { type: "enable_plugins", enable_plugins: [value] };
        if (type === "set_config" || type === "append_config")
          return {
            type: "config_overrides",
            ...(type === "append_config" ? { append: true } : {}),
            config_overrides: { [action.key]: value },
          };
        if (type === "set_depth")
          return { type: "max_depth", max_depth: Number(value) };
        if (type === "move_folder")
          return { type: "folder", folder_id: value || null };
        if (type === "visibility")
          return { type: "permissions", permissions: value };
        if (type === "python") return { type, code: value };
        if (type === "shell") return { type, command: value };
        return { type, [type]: value };
      })),
    };
  }

  let apiSchema = null,
    apiOperations = [],
    apiError = "";
  function deref(schema) {
    if (!schema) return {};
    if (schema.$ref) {
      const value = schema.$ref
        .split("/")
        .slice(1)
        .reduce((obj, key) => obj?.[key], apiSchema);
      return {
        ...value,
        ...Object.fromEntries(
          Object.entries(schema).filter(([key]) => key !== "$ref"),
        ),
      };
    }
    return schema;
  }
  function concreteSchema(schema) {
    schema = deref(schema);
    if (schema.anyOf || schema.oneOf) {
      const choices = schema.anyOf || schema.oneOf;
      return {
        ...schema,
        ...deref(choices.find((s) => s.type !== "null") || choices[0]),
      };
    }
    return schema;
  }
  // Reconstruct the generated API form from the HTTP request itself. There is no
  // persisted operation ID that could drift when Ninja routes change.
  function hydrateAPIPreset(action) {
    if (
      action.type !== "http_request" ||
      action.preset ||
      !action.value.startsWith("/api/")
    )
      return;
    const url = new URL(action.value, location.origin),
      path = decodeURIComponent(url.pathname);
    for (const op of apiOperations.filter(
      (op) => op.method === action.method,
    )) {
      const names = [];
      const pattern = op.path
        .split(/(\{[^}]+\})/)
        .map((part) => {
          if (part.startsWith("{")) {
            names.push(part.slice(1, -1));
            return "([^/]+)";
          }
          return part.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
        })
        .join("");
      const match = path.match(new RegExp("^" + pattern + "$"));
      if (!match) continue;
      const args = {};
      for (const field of fieldsFor(op)) {
        let value;
        if (field.location === "path")
          value = match[names.indexOf(field.name) + 1];
        else if (field.location === "query")
          value = url.searchParams.get(field.name);
        else if (field.location === "header")
          value = JSON.parse(action.headers || "{}")[field.name];
        else if (field.location === "body_raw") value = action.body;
        else if (field.location === "body") value = action.body?.[field.name];
        if (value !== undefined && value !== null)
          args[fieldKey(field)] =
            typeof value === "object"
              ? JSON.stringify(value, null, 2)
              : String(value);
      }
      action.preset = "archivebox";
      action.operation = op.id;
      action.args = args;
      return;
    }
  }
  function operationOf(a) {
    return apiOperations.find((op) => op.id === a.operation);
  }
  function fieldsFor(op) {
    if (!op) return [];
    const fields = (op.parameters || [])
      .filter((p) => ["path", "query", "header"].includes(p.in))
      .map((p) => ({ ...p, location: p.in }));
    const schema = concreteSchema(
      op.requestBody?.content?.["application/json"]?.schema,
    );
    if (schema.properties) {
      for (const [name, property] of Object.entries(schema.properties))
        fields.push({
          name,
          location: "body",
          schema: property,
          required: (schema.required || []).includes(name),
        });
    } else if (op.requestBody)
      fields.push({
        name: "body",
        location: "body_raw",
        schema,
        required: op.requestBody.required,
      });
    return fields;
  }
  function fieldKey(field) {
    return field.location + ":" + field.name;
  }
  function fieldValue(a, field) {
    return a.args?.[fieldKey(field)] ?? "";
  }
  function inputField(a, field) {
    const schema = concreteSchema(field.schema),
      key = fieldKey(field),
      value = fieldValue(a, field);
    const label = schema.title || field.name.replaceAll("_", " ");
    const attrs = `data-api-field="${esc(key)}" aria-label="${esc(field.name)} (${
      esc(field.location)
    })" title="${esc(field.description || schema.description || "")}"`;
    let input;
    if (schema.enum) {
      input =
        `<select ${attrs}><option value="">—</option>` +
        schema.enum
          .map(
            (v) =>
              `<option value="${esc(v)}" ${
                String(v) === String(value) ? "selected" : ""
              }>${esc(v)}</option>`,
          )
          .join("") +
        "</select>";
    } else if (schema.type === "boolean") {
      input = `<select ${attrs}><option value="">—</option><option value="true" ${
        value === "true" ? "selected" : ""
      }>True</option><option value="false" ${
        value === "false" ? "selected" : ""
      }>False</option></select>`;
    } else if (
      ["object", "array"].includes(schema.type) ||
      field.location === "body_raw"
    ) {
      input = `<textarea ${attrs} rows="2" spellcheck="false" placeholder="${
        schema.type === "array" ? "[]" : "{}"
      }">${esc(value)}</textarea>`;
    } else {
      input = `<input ${attrs} value="${esc(value)}" placeholder="${esc(
        schema.default ?? schema.format ?? schema.type ?? "",
      )}" ${
        schema.type === "integer" || schema.type === "number"
          ? 'inputmode="decimal"'
          : ""
      }>`;
    }
    return `<label class="api-field"><span>${esc(label)}${
      field.required ? '<b aria-label="required"> *</b>' : ""
    }<small>${
      field.location === "body_raw" ? "body" : esc(field.location)
    }</small></span>${input}</label>`;
  }
  function apiFields(a) {
    if (!apiSchema)
      return `<div class="small muted">${
        esc(apiError || "Loading API operations…")
      }</div>`;
    const op = operationOf(a),
      groups = [...new Set(apiOperations.map((o) => o.group))];
    let html =
      '<label class="api-operation-label">API operation<select class="api-operation" aria-label="API operation"><option value="">Choose an operation…</option>' +
      groups
        .map(
          (group) =>
            `<optgroup label="${esc(group)}">` +
            apiOperations
              .filter((o) => o.group === group)
              .map(
                (o) =>
                  `<option value="${esc(o.id)}" ${
                    o.id === a.operation ? "selected" : ""
                  }>${esc(o.method)} · ${esc(o.summary || o.path)}</option>`,
              )
              .join("") +
            "</optgroup>",
        )
        .join("") +
      "</select></label>";
    if (!op) return html;
    html += `<div class="api-route"><span>${esc(op.method)}</span><code>${esc(
      op.path,
    )}</code></div>`;
    const fields = fieldsFor(op),
      required = fields.filter((f) => f.required),
      optional = fields.filter((f) => !f.required);
    html += required.map((f) => inputField(a, f)).join("");
    if (optional.length)
      html +=
        `<details class="api-optional"><summary>Optional fields <span class="count">${optional.length}</span></summary>` +
        optional.map((f) => inputField(a, f)).join("") +
        "</details>";
    return html;
  }
  function configureOperation(a, id) {
    const op = apiOperations.find((o) => o.id === id);
    a.operation = id;
    a.args = {};
    a.method = op?.method || "POST";
    a.value = op?.path || "";
    if (op)
      for (const field of fieldsFor(op)) {
        if (
          field.location === "path" &&
          field.name === modelName(current.ref).toLowerCase() + "_id"
        )
          a.args[fieldKey(field)] = "{{ object.id }}";
      }
  }
  function typedValue(value, field) {
    const s = concreteSchema(field.schema);
    if (value.includes("{{")) return value;
    if (
      ["object", "array", "boolean", "integer", "number"].includes(s.type) ||
      field.location === "body_raw"
    ) {
      const parsed = JSON.parse(value);
      if (s.type === "integer" && !Number.isInteger(parsed))
        throw Error("Enter an integer for " + field.name);
      if (s.type === "number" && typeof parsed !== "number")
        throw Error("Enter a number for " + field.name);
      if (s.type === "boolean" && typeof parsed !== "boolean")
        throw Error("Enter true or false for " + field.name);
      if (s.type === "array" && !Array.isArray(parsed))
        throw Error("Enter an array for " + field.name);
      if (
        s.type === "object" &&
        (!parsed || Array.isArray(parsed) || typeof parsed !== "object")
      )
        throw Error("Enter an object for " + field.name);
      return parsed;
    }
    return value;
  }
  // WHY one compiler: the API picker only fills an HTTP request. operationId and
  // per-field editor values must not become a second delivery/execution system.
  // Paths, methods, parameter schemas and bodies come from Ninja's OpenAPI output.
  function requestFor(a, validate = false) {
    if (a.preset !== "archivebox")
      return {
        method: a.method || "POST",
        url: a.value,
        headers: a.headers || "{}",
        body:
          a.bodyText !== undefined
            ? a.bodyText
              ? JSON.parse(a.bodyText)
              : null
            : a.body,
      };
    const op = operationOf(a);
    if (!op) {
      if (validate) throw Error("Choose an API operation");
      return { method: "", url: "Choose an API operation" };
    }
    let url = op.path,
      body = {},
      headers = {},
      query = [];
    for (const field of fieldsFor(op)) {
      const value = fieldValue(a, field);
      if (value === "") {
        if (validate && field.required) throw Error("Enter " + field.name);
        continue;
      }
      const typed = typedValue(String(value), field);
      if (field.location === "path")
        url = url.replace(
          "{" + field.name + "}",
          String(value).includes("{{") ? value : encodeURIComponent(value),
        );
      else if (field.location === "query")
        query.push(
          encodeURIComponent(field.name) +
            "=" +
            encodeURIComponent(
              typeof typed === "object" ? JSON.stringify(typed) : String(typed),
            ),
        );
      else if (field.location === "header") headers[field.name] = typed;
      else if (field.location === "body_raw") body = typed;
      else body[field.name] = typed;
    }
    if (query.length) url += "?" + query.join("&");
    return {
      method: op.method,
      url,
      headers,
      body: fieldsFor(op).some(
        (f) =>
          (f.location === "body_raw" || f.location === "body") &&
          fieldValue(a, f) !== "",
      )
        ? body
        : undefined,
    };
  }
  function actionSummary(a) {
    if (a.type === "seal_snapshot") return types[a.type];
    if (a.type === "new_crawl")
      return [types[a.type], a.url, (a.max_depth ?? "") !== "" && "Depth " + a.max_depth,
        String(a.only_new) === "true" && "Only new URLs", a.value].filter(Boolean).join(" · ");
    if (["python", "shell"].includes(a.type))
      return types[a.type] + " · JSON stdin + UUID, type, event arguments";
    if (a.type !== "http_request")
      return (
        types[a.type] +
        ": " +
        (a.key ? a.key + " = " : "") +
        (a.value === "ytdlp" ? "yt-dlp" : a.value)
      );
    try {
      const r = requestFor(a);
      return (
        r.method +
        " " +
        r.url +
        (r.body ? "\n" + JSON.stringify(r.body, null, 2) : "")
      );
    } catch (error) {
      return error.message;
    }
  }
  // Fetch on load so adding an API endpoint needs no edits to this action catalog.
  async function loadCatalog() {
    try {
      const response = await fetch(root.dataset.apiUrl, { cache: "no-store" });
      if (!response.ok) throw Error();
      apiSchema = await response.json();
      apiOperations = Object.entries(apiSchema.paths).flatMap(([path, item]) =>
        Object.entries(item)
          .filter(([method]) =>
            [
              "get",
              "post",
              "put",
              "patch",
              "delete",
              "head",
              "options",
            ].includes(method),
          )
          .map(([method, op]) => ({
            ...op,
            path,
            method: method.toUpperCase(),
            id: op.operationId || method + " " + path,
            group: op.tags?.[0] || "API",
            parameters: [...(item.parameters || []), ...(op.parameters || [])],
          })),
      );
    } catch {
      apiError = "API catalog unavailable";
    }
    hooks.forEach((h) => h.actions.forEach(hydrateAPIPreset));
    if (current) {
      current.actions.forEach(hydrateAPIPreset);
      renderActions();
    }
  }
  loadCatalog();

  const snippetDefaults = {
    python:
      'import json\nimport sys\n\nobject_id, object_type, event_type, *extra_args = sys.argv[1:]\ndata = json.load(sys.stdin)\n\n# Object fields and event metadata are already in data.\nprint(f"{event_type}: {object_type} {object_id}")\nprint(json.dumps(data, indent=2))\n\n# Optional: call ArchiveBox\'s Python APIs.\n# from archivebox.config.django import setup_django\n# setup_django()\n',
    shell:
      '#!/usr/bin/env bash\nset -euo pipefail\n\nobject_id="$1"\nobject_type="$2"\nevent_type="$3"\nshift 3  # Remaining event arguments are in "$@".\n\n# Object fields and event metadata arrive as JSON on stdin.\ndata="$(cat)"\nprintf \'%s\\n\' "$data" > "hook-${object_id}.json"\nprintf \'%s: %s %s\\n\' "$event_type" "$object_type" "$object_id"\n\n# printf \'%s\\n\' "$data" | jq \'.url\'\n# archivebox status\n',
  };
  // Cosmetic highlighting only; the textarea remains the source of truth for code.
  // Escape every token before inserting markup so snippets never execute in this UI.
  function highlighted(code) {
    const pattern =
      /(#[^\n]*|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\b(?:import|from|as|if|else|for|in|is|not|None|True|False|def|return|with|try|except|raise|class)\b|\b(?:print|json|sys|setup_django|apps|set|printf|cat|echo|jq|archivebox)\b|\$[A-Za-z_][A-Za-z_0-9]*|\b\d+\b)/g;
    let result = "",
      offset = 0;
    for (const m of code.matchAll(pattern)) {
      result += esc(code.slice(offset, m.index));
      const t = m[0],
        kind = t.startsWith("#")
          ? "comment"
          : t.startsWith('"') || t.startsWith("'")
            ? "string"
            : /^\d+$/.test(t)
              ? "number"
              : t.startsWith("$")
                ? "variable"
                : /^(import|from|as|if|else|for|in|is|not|None|True|False|def|return|with|try|except|raise|class)$/.test(
                      t,
                    )
                  ? "keyword"
                  : "function";
      result += `<span class="syntax-${kind}">${esc(t)}</span>`;
      offset = m.index + t.length;
    }
    return result + esc(code.slice(offset)) + "\n";
  }
  function snippetFields(a) {
    const language = a.type === "python" ? "Python" : "Bash";
    return `<div class="code-caption"><span>${language}</span><span>JSON stdin · $1 UUID · $2 object_type · $3 event</span></div><div class="code-editor"><pre aria-hidden="true"><code>${highlighted(a.value)}</code></pre><textarea class="snippet-source" aria-label="${language} code" spellcheck="false" autocapitalize="off" autocomplete="off" wrap="off">${esc(
      a.value,
    )}</textarea></div>`;
  }
  function syncCodeEditor(input) {
    const pre = input.previousElementSibling;
    pre.scrollTop = input.scrollTop;
    pre.scrollLeft = input.scrollLeft;
  }
  document.addEventListener(
    "scroll",
    (e) => {
      if (e.target.classList?.contains("snippet-source"))
        syncCodeEditor(e.target);
    },
    true,
  );
  document.addEventListener("keydown", (e) => {
    if (
      e.key === "Tab" &&
      e.target.classList.contains("snippet-source") &&
      !e.shiftKey
    ) {
      e.preventDefault();
      e.target.setRangeText(
        "    ",
        e.target.selectionStart,
        e.target.selectionEnd,
        "end",
      );
      e.target.dispatchEvent(new Event("input", { bubbles: true }));
    }
  });

  const params = new URLSearchParams(location.search);
  // Webhooks shares the Rules editor. Apply the HTTP filter before the first paint.
  if (params.get("filter") === "http") $("filter").value = "http";
  renderList();
  renderActivity();
  const selected = params.get("rule") || params.get("webhook");
  if (params.has("webhook")) {
    // Keep existing bookmarks usable while copying the current URL gives a Rule link.
    params.delete("webhook");
    if (selected) params.set("rule", selected);
    const query = params.toString();
    history.replaceState(null, "", baseURL + (query ? "?" + query : "") + location.hash);
  }
  if (selected === "new") {
    openEditor(null);
  } else if (selected && hooks.some((h) => h.id === selected)) {
    openEditor(selected);
  }
  const selectedView = new URLSearchParams(location.search).get("view");
  if (["subscriptions", "activity", "events"].includes(selectedView))
    document.querySelector(`[data-tab="${selectedView}"]`).click();
  function layout() {
    root.style.setProperty(
      "--webhook-top",
      Math.max(0, root.getBoundingClientRect().top) + "px",
    );
  }
  new ResizeObserver(layout).observe(document.getElementById("header"));
  window.addEventListener("resize", layout);
  layout();
})();
