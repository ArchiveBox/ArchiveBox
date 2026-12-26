__package__ = "archivebox.core"

from django.forms.models import ModelChoiceIterator
from typing import cast
import json
import re
from django import forms
from django.db.models.manager import BaseManager
from django.db.models.query import QuerySet
from django.core.exceptions import ValidationError
from django.template.loader import render_to_string
from django.utils.html import escape, format_html
from django.utils.safestring import mark_safe

from archivebox.core.tag_colors import tag_color_style


class PermissionWidget(forms.CheckboxSelectMultiple):
    """Keep Django's field, option IDs and validation. Group its choices by content type."""

    def render(self, name, value, attrs=None, renderer=None):
        rows = {}
        actions = {"view": "View", "add": "Add", "change": "Edit", "delete": "Delete"}
        for _, options, _ in self.optgroups(name, self.format_value(value), attrs):
            for option in options:
                permission = option["value"].instance
                content = permission.content_type
                model = content.model_class()
                action = permission.codename.removesuffix(f"_{content.model}")
                label = actions.get(action, permission.name)
                row = rows.setdefault(
                    content.pk,
                    {
                        "model": str(model._meta.verbose_name_plural).capitalize() if model else content.model,
                        "app": content.app_label,
                        "options": [],
                    },
                )
                option.update(action=action, label=label)
                row["options"].append(option)
        for row in rows.values():
            row["options"].sort(key=lambda item: list(actions).index(item["action"]) if item["action"] in actions else len(actions))
        return render_to_string(
            "admin/permissions.html",
            {"rows": sorted(rows.values(), key=lambda row: row["model"])},
        )


class FolderPicker(forms.Select):
    """Render the current folder only. The browser requests choices on demand."""

    def __init__(self, attrs=None, *, destination=False, exclude=None):
        options = {"data-picker": "folder", **(attrs or {})}
        if destination:
            options["data-picker-destination"] = "true"
        if exclude:
            options["data-picker-exclude"] = str(exclude)
        super().__init__(options)

    def optgroups(self, name, value, attrs=None):
        from archivebox.core.models import Folder
        from archivebox.uuid_compat import compact_uuid

        choices = []
        iterator = cast(ModelChoiceIterator, self.choices)
        if iterator.field.empty_label is not None:
            choices.append(("", iterator.field.empty_label))
        try:
            value = [str(compact_uuid(item)) if item else "" for item in value]
            selected = [item for item in value if item]
            choices.extend(
                (item["id"], item["name"])
                for item in Folder.picker_choices(iterator.queryset.filter(pk__in=selected), visible=iterator.queryset)
            )
        except (ValidationError, ValueError):
            pass  # The bound field displays the invalid-choice error.
        widget = forms.Select(choices=choices)
        return widget.optgroups(name, value, attrs)


class ScheduleWidget(forms.TextInput):
    """Editable schedule with local, non-submitting alias shortcuts."""

    class Media:
        css = {"all": ["schedule-presets.css"]}
        js = [forms.Script("schedule-presets.js", defer=True)]

    def render(self, name, value, attrs=None, renderer=None):
        input_html = super().render(name, value, attrs, renderer)
        return format_html(
            '<span class="schedule-presets">{}'
            '<span class="schedule-presets-shortcuts" role="group" aria-label="Schedule shortcuts">'
            '<button type="button" data-schedule-preset="daily" aria-label="Set schedule to daily">[daily]</button>'
            '<button type="button" data-schedule-preset="weekly" aria-label="Set schedule to weekly">[weekly]</button>'
            "</span></span>",
            input_html,
        )


class TagEditorWidget(forms.Widget):
    """
    A widget that renders tags as clickable pills with inline editing.
    - Displays existing tags alphabetically as styled pills with X remove button
    - Text input with HTML5 datalist for autocomplete suggestions
    - Press Enter or Space to create new tags (auto-creates if doesn't exist)
    - Uses AJAX for autocomplete and tag creation
    """

    template_name = ""  # We render manually

    class Media:
        css = {"all": []}
        js = []

    def __init__(self, attrs=None, snapshot_id=None, *, create_redirect=None, single_name=False):
        self.snapshot_id = snapshot_id
        self.create_redirect = create_redirect
        self.single_name = single_name
        super().__init__(attrs)

    def _escape(self, value):
        """Escape HTML entities in value."""
        return escape(str(value)) if value else ""

    def _normalize_id(self, value):
        """Normalize IDs for HTML + JS usage (letters, digits, underscore; JS-safe start)."""
        normalized = re.sub(r"[^A-Za-z0-9_]", "_", str(value))
        if not normalized or not re.match(r"[A-Za-z_]", normalized):
            normalized = f"t_{normalized}"
        return normalized

    def _json_for_inline_script(self, value):
        """Serialize JSON so it cannot close the surrounding inline <script> tag."""
        return json.dumps(value).translate(
            {
                ord(">"): "\\u003E",
                ord("<"): "\\u003C",
                ord("&"): "\\u0026",
            },
        )

    def render(self, name, value, attrs=None, renderer=None):
        """
        Render the tag editor widget.

        Args:
            name: Field name
            value: Can be:
                - QuerySet of Tag objects (from M2M field)
                - List of tag names
                - Comma-separated string of tag names
                - None
            attrs: HTML attributes
            renderer: Not used
        """
        # Parse value to get list of tag names
        tags = []
        if value:
            if isinstance(value, (BaseManager, QuerySet)):
                tags = sorted([tag.name for tag in value.all()])
            elif isinstance(value, (list, tuple)):
                from archivebox.core.models import Tag

                if value and isinstance(value[0], Tag):  # List of Tag objects
                    tags = sorted([tag.name for tag in value])
                else:  # List of strings or IDs
                    # Could be tag IDs from form submission
                    from archivebox.core.models import Tag

                    tag_names = []
                    for v in value:
                        if isinstance(v, str) and not v.isdigit():
                            tag_names.append(v)
                        else:
                            try:
                                tag = Tag.objects.get(pk=v)
                                tag_names.append(tag.name)
                            except (Tag.DoesNotExist, ValueError):
                                if isinstance(v, str):
                                    tag_names.append(v)
                    tags = sorted(tag_names)
            elif isinstance(value, str):
                tags = sorted([t.strip() for t in value.split(",") if t.strip()])

        attrs = self.build_attrs(self.attrs, attrs)
        widget_id_raw = attrs.get("id", name)
        widget_id = self._normalize_id(widget_id_raw)

        # Build pills HTML
        pills_html = ""
        for tag in tags:
            pills_html += f'''
                <span class="tag-pill" data-tag="{self._escape(tag)}" style="{tag_color_style(tag)}">
                    {self._escape(tag)}
                    <button type="button" class="tag-remove-btn" data-tag-name="{self._escape(tag)}">&times;</button>
                </span>
            '''

        if self.single_name:
            name_attrs = f'name="{self._escape(name)}" maxlength="100" data-tag-merge-input'
        else:
            name_attrs = f'''onkeydown="handleTagKeydown_{widget_id}(event)"
                onkeypress="if({str(not self.create_redirect).lower()} && (event.key==='Enter' || event.keyCode===13 || event.key===' ' || event.code==='Space' || event.key==='Spacebar')){{event.preventDefault(); event.stopPropagation();}}"'''
        input_html = f'''<input type="text" id="{widget_id}_input" class="tag-inline-input" list="{widget_id}_datalist"
                 placeholder="{self._escape(attrs.get("placeholder", "Add tag..."))}"
                 aria-label="{self._escape(attrs.get("aria-label", "Add tag"))}" autocomplete="off"
                 data-tag-suggestions="/api/v1/core/tags/autocomplete/" {name_attrs}>
                 <datalist id="{widget_id}_datalist"></datalist>'''
        if self.single_name:
            return mark_safe(f'<span class="tag-editor-container">{input_html}</span>')

        tags_json = self._json_for_inline_script(tags)
        create_redirect = self._json_for_inline_script(self.create_redirect)

        # Build the widget HTML
        html = f'''
        <div id="{widget_id}_container" class="tag-editor-container" onclick="focusTagInput_{widget_id}(event)">
            <div id="{widget_id}_pills" class="tag-pills">
                {pills_html}
            </div>
            {input_html}
            <input type="hidden" name="{name}" id="{widget_id}" value="{self._escape(",".join(tags))}">
        </div>

        {'<p class="tag-list-create-status" role="status"></p>' if self.create_redirect else ""}
        <script>
        (function() {{
            var createRedirect = {create_redirect};
            var currentTags_{widget_id} = {tags_json};

            window.focusTagInput_{widget_id} = function(event) {{
                if (event.target.classList.contains('tag-remove-btn')) return;
                document.getElementById('{widget_id}_input').focus();
            }};

            window.updateHiddenInput_{widget_id} = function() {{
                var hiddenInput = document.getElementById('{widget_id}');
                if (!hiddenInput) {{
                    return;
                }}
                hiddenInput.value = currentTags_{widget_id}.join(',');
                hiddenInput.dispatchEvent(new Event('input', {{ bubbles: true }}));
                hiddenInput.dispatchEvent(new Event('change', {{ bubbles: true }}));
            }};

            function normalizeTags_{widget_id}(value) {{
                var rawTags = Array.isArray(value) ? value : String(value || '').split(',');
                var seen = {{}};
                return rawTags
                    .map(function(tag) {{ return String(tag || '').trim(); }})
                    .filter(function(tag) {{
                        if (!tag) return false;
                        var normalized = tag.toLowerCase();
                        if (seen[normalized]) return false;
                        seen[normalized] = true;
                        return true;
                    }})
                    .sort(function(a, b) {{
                        return a.toLowerCase().localeCompare(b.toLowerCase());
                    }});
            }}

            window.setTags_{widget_id} = function(value, options) {{
                currentTags_{widget_id} = normalizeTags_{widget_id}(value);
                rebuildPills_{widget_id}();
                if (!(options && options.skipHiddenUpdate)) {{
                    updateHiddenInput_{widget_id}();
                }}
            }};

            window.syncTagEditorFromHidden_{widget_id} = function() {{
                var hiddenInput = document.getElementById('{widget_id}');
                if (!hiddenInput) {{
                    return;
                }}
                setTags_{widget_id}(hiddenInput.value, {{ skipHiddenUpdate: true }});
            }};

            function getApiKey() {{
                return (window.ARCHIVEBOX_API_KEY || '').trim();
            }}

            function buildApiUrl(path) {{
                var apiKey = getApiKey();
                if (!apiKey) return path;
                var sep = path.indexOf('?') !== -1 ? '&' : '?';
                return path + sep + 'api_key=' + encodeURIComponent(apiKey);
            }}

            function buildApiHeaders() {{
                var headers = {{
                    'Content-Type': 'application/json',
                }};
                var apiKey = getApiKey();
                if (apiKey && !createRedirect) headers['X-ArchiveBox-API-Key'] = apiKey;
                var csrfToken = getCSRFToken();
                if (csrfToken) headers['X-CSRFToken'] = csrfToken;
                return headers;
            }}

            function createTag(tagName) {{
                var path = '/api/v1/core/tags/create/';
                return fetch(createRedirect ? path : buildApiUrl(path), {{
                    method: 'POST',
                    headers: buildApiHeaders(),
                    body: JSON.stringify({{ name: tagName }})
                }});
            }}

            function createStandaloneTag(input, name) {{
                if (!name || input.readOnly) return;
                var status = document.querySelector('.tag-list-create-status');
                input.readOnly = true;
                status.textContent = '';
                createTag(name).then(async function(response) {{
                    if (!response.ok) throw new Error('Tag creation failed');
                    var data = await response.json();
                    if (!data.success || !data.tag_name) throw new Error('Tag creation failed');
                    var url = new URL(createRedirect, window.location.origin);
                    url.searchParams.set('q', data.tag_name);
                    window.location.assign(url.href);
                }}).catch(function() {{
                    input.readOnly = false;
                    status.textContent = 'Could not add the tag. Try again.';
                }});
            }}

            window.addTag_{widget_id} = function(tagName) {{
                tagName = tagName.trim();
                if (!tagName) return;

                // Check if tag already exists (case-insensitive)
                var exists = currentTags_{widget_id}.some(function(t) {{
                    return t.toLowerCase() === tagName.toLowerCase();
                }});
                if (exists) {{
                    document.getElementById('{widget_id}_input').value = '';
                    return;
                }}

                // Add to current tags
                currentTags_{widget_id}.push(tagName);
                currentTags_{widget_id} = normalizeTags_{widget_id}(currentTags_{widget_id});

                // Rebuild pills
                rebuildPills_{widget_id}();
                updateHiddenInput_{widget_id}();

                // Clear input
                document.getElementById('{widget_id}_input').value = '';

                // Create tag via API if it doesn't exist (fire and forget)
                createTag(tagName).catch(function(err) {{
                    console.log('Tag creation note:', err);
                }});
            }};

            window.removeTag_{widget_id} = function(tagName) {{
                currentTags_{widget_id} = currentTags_{widget_id}.filter(function(t) {{
                    return t.toLowerCase() !== tagName.toLowerCase();
                }});
                rebuildPills_{widget_id}();
                updateHiddenInput_{widget_id}();
            }};

            window.rebuildPills_{widget_id} = function() {{
                var container = document.getElementById('{widget_id}_pills');
                container.innerHTML = '';
                currentTags_{widget_id}.forEach(function(tag) {{
                    var pill = document.createElement('span');
                    pill.className = 'tag-pill';
                    pill.setAttribute('data-tag', tag);
                    window.applyArchiveBoxTagColor(pill, tag);

                    var tagText = document.createTextNode(tag);
                    pill.appendChild(tagText);

                    var removeBtn = document.createElement('button');
                    removeBtn.type = 'button';
                    removeBtn.className = 'tag-remove-btn';
                    removeBtn.setAttribute('data-tag-name', tag);
                    removeBtn.innerHTML = '&times;';
                    pill.appendChild(removeBtn);

                    container.appendChild(pill);
                }});
            }};

            // Add event delegation for remove buttons
            document.getElementById('{widget_id}_pills').addEventListener('click', function(event) {{
                if (event.target.classList.contains('tag-remove-btn')) {{
                    var tagName = event.target.getAttribute('data-tag-name');
                    if (tagName) {{
                        removeTag_{widget_id}(tagName);
                    }}
                }}
            }});

            document.getElementById('{widget_id}').addEventListener('change', function() {{
                syncTagEditorFromHidden_{widget_id}();
            }});

            document.getElementById('{widget_id}').addEventListener('archivebox:sync-tags', function() {{
                syncTagEditorFromHidden_{widget_id}();
            }});

            window.handleTagKeydown_{widget_id} = function(event) {{
                var input = event.target;
                var value = input.value.trim();
                var isSpace = event.key === ' ' || event.code === 'Space' || event.key === 'Spacebar';
                var isEnter = event.key === 'Enter' || event.keyCode === 13;
                var isComma = event.key === ',';

                if (createRedirect) {{
                    if (isEnter && !event.isComposing) {{
                        event.preventDefault();
                        event.stopPropagation();
                        createStandaloneTag(input, value);
                    }}
                    return;
                }}
                if (isEnter || isSpace || isComma) {{
                    event.preventDefault();
                    event.stopPropagation();
                    if (value) {{
                        // Treat commas and whitespace as tag boundaries.
                        value.split(/[\\s,]+/).forEach(function(tag) {{
                            addTag_{widget_id}(tag.trim());
                        }});
                    }}
                    return false;
                }} else if (event.key === 'Backspace' && !value && currentTags_{widget_id}.length > 0) {{
                    // Remove last tag on backspace when input is empty
                    var lastTag = currentTags_{widget_id}.pop();
                    rebuildPills_{widget_id}();
                    updateHiddenInput_{widget_id}();
                }}
            }};

            function escapeHtml(text) {{
                var div = document.createElement('div');
                div.textContent = text;
                return div.innerHTML;
            }}

            function getCSRFToken() {{
                var cookies = document.cookie.split(';');
                for (var i = 0; i < cookies.length; i++) {{
                    var cookie = cookies[i].trim();
                    if (cookie.startsWith('csrftoken=')) {{
                        return cookie.substring('csrftoken='.length);
                    }}
                }}
                // Fallback to hidden input
                var input = document.querySelector('input[name="csrfmiddlewaretoken"]');
                return input ? input.value : '';
            }}

            // The server already rendered the pills. Reconcile restored form
            // values only after the deferred tag color script has loaded.
            if (document.readyState === 'loading') {{
                document.addEventListener('DOMContentLoaded', syncTagEditorFromHidden_{widget_id}, {{ once: true }});
            }} else {{
                syncTagEditorFromHidden_{widget_id}();
            }}
        }})();
        </script>
        '''

        return mark_safe(html)


class URLFiltersWidget(forms.Widget):
    """Render URL allowlist / denylist controls with same-domain autofill."""

    template_name = ""

    def __init__(
        self,
        attrs=None,
        *,
        source_selector='textarea[name="url"]',
        auto_update_allowlist=True,
        collapse_patterns=False,
        sync_config=True,
    ):
        self.source_selector = source_selector
        self.sync_config = sync_config
        self.auto_update_allowlist = auto_update_allowlist
        self.collapse_patterns = collapse_patterns
        super().__init__(attrs)

    def render(self, name, value, attrs=None, renderer=None):
        value = value if isinstance(value, dict) else {}
        widget_id_raw = attrs.get("id", name) if attrs else name
        widget_id = re.sub(r"[^A-Za-z0-9_]", "_", str(widget_id_raw)) or name
        value = value or {}
        labels = {"allowlist": "Limit crawl to", "denylist": "Always exclude"}
        rule_editors = {
            key: render_to_string(
                "config/url_rules_control.html",
                {
                    "field": {
                        "key": f"URL_{key.upper()}",
                        "default_denylist": value.get("default_denylist"),
                        "persona_id": value.get("persona_id"),
                        "label": labels[key],
                        "input_name": f"{name}_{key}",
                        "input_id": f"{widget_id}_{key}",
                        "value": value.get(key, "") or "",
                    },
                },
            )
            for key in labels
        }
        same_domain_checked = " checked" if value.get("same_domain_only") else ""
        subpaths_checked = " checked" if value.get("subpaths_only") else ""
        only_new_checked = " checked" if value.get("only_new") else ""
        patterns_help = '<div class="help-text">One regex or domain per line. If a URL matches both lists, it’s excluded.</div>'
        patterns_start = '<details class="url-filter-patterns"><summary>URL filters</summary>' if self.collapse_patterns else ""
        patterns_end = patterns_help + "</details>" if self.collapse_patterns else ""

        return mark_safe(f'''
        <div id="{widget_id}_container" class="url-filters-widget">
            <input type="hidden" name="{name}" value="">
            {patterns_start}
            <div class="url-filters-grid">
                <div class="url-filters-column">
                    <div class="url-filter-label-row">
                        <label for="{widget_id}_allowlist" class="url-filter-label"><span class="url-filter-label-main">{labels["allowlist"]}</span></label>
                    </div>
                    {rule_editors["allowlist"]}
                </div>
                <div class="url-filters-column">
                    <div class="url-filter-label-row">
                        <label for="{widget_id}_denylist" class="url-filter-label"><span class="url-filter-label-main">{labels["denylist"]}</span></label>
                    </div>
                    {rule_editors["denylist"]}
                </div>
            </div>
            {patterns_end}
            <label class="url-filters-toggle" for="{widget_id}_same_domain_only">
                <input type="checkbox" id="{widget_id}_same_domain_only" name="{name}_same_domain_only" value="1"{same_domain_checked}>
                <span>Same domain only</span>
            </label>
            <label class="url-filters-toggle" for="{widget_id}_subpaths_only">
                <input type="checkbox" id="{widget_id}_subpaths_only" name="{name}_subpaths_only" value="1"{subpaths_checked}>
                <span>Subpaths only</span>
            </label>
            <label class="url-filters-toggle url-filters-toggle-with-help" for="{widget_id}_only_new">
                <input type="checkbox" id="{widget_id}_only_new" name="{name}_only_new" value="1"{only_new_checked}>
                <span>Only new URLs</span>
                <small>skip URLs you've previously saved</small>
            </label>
            {"" if self.collapse_patterns else patterns_help}
            <script>
            (function() {{
                var allowlistField = document.getElementById('{widget_id}_allowlist');
                var denylistField = document.getElementById('{widget_id}_denylist');
                var sameDomainOnly = document.getElementById('{widget_id}_same_domain_only');
                var subpathsOnly = document.getElementById('{widget_id}_subpaths_only');
                var sourceField = document.querySelector({json.dumps(self.source_selector)});
                var lastAutoGeneratedAllowlist = '';
                if (!allowlistField || !sameDomainOnly || !subpathsOnly || !sourceField) {{
                    return;
                }}

                function extractUrl(line) {{
                    var trimmed = String(line || '').trim();
                    if (!trimmed || trimmed.charAt(0) === '#') {{
                        return '';
                    }}
                    if (trimmed.charAt(0) === '{{') {{
                        try {{
                            var record = JSON.parse(trimmed);
                            return String(record.url || '').trim();
                        }} catch (error) {{
                            return '';
                        }}
                    }}
                    return trimmed;
                }}

                function escapeRegex(text) {{
                    return String(text || '').replace(/[.*+?^${{}}()|[\\]\\\\]/g, '\\\\$&');
                }}

                function buildHostRegex(domains) {{
                    if (!domains.length) {{
                        return '';
                    }}
                    return '^https?://(' + domains.map(escapeRegex).join('|') + ')([:/]|$)';
                }}

                function buildSubpathRegex(paths) {{
                    if (!paths.length) {{
                        return '';
                    }}
                    return paths.map(function(item) {{
                        if (item.path === '/') {{
                            return '^https?://' + escapeRegex(item.host) + '([/?#]|$)';
                        }}
                        if (item.path.endsWith('/')) {{
                            return '^https?://' + escapeRegex(item.host) + escapeRegex(item.path);
                        }}
                        return '^https?://' + escapeRegex(item.host) + escapeRegex(item.path) + '([/?#]|$)';
                    }}).join('\\n');
                }}

                function getSubpathPrefix(parsed) {{
                    var pathname = String(parsed.pathname || '/').replace(/\\/+/g, '/');
                    if (!pathname || pathname === '/') {{
                        return '/';
                    }}
                    if (pathname.endsWith('/')) {{
                        return pathname;
                    }}
                    var lastSlash = pathname.lastIndexOf('/');
                    var lastPart = pathname.slice(lastSlash + 1);
                    if (lastPart.indexOf('.') !== -1) {{
                        return pathname.slice(0, lastSlash + 1) || '/';
                    }}
                    return pathname;
                }}

                function getConfigEditorRows() {{
                    return document.getElementById('id_config_rows');
                }}

                function getConfigUpdater() {{
                    return window.updateHiddenField_id_config || null;
                }}

                function findConfigRow(key) {{
                    var rows = getConfigEditorRows();
                    if (!rows) {{
                        return null;
                    }}
                    var matches = Array.prototype.filter.call(rows.querySelectorAll('.key-value-row'), function(row) {{
                        var keyInput = row.querySelector('.kv-key');
                        return keyInput && keyInput.value.trim() === key;
                    }});
                    return matches.length ? matches[0] : null;
                }}

                function addConfigRow() {{
                    if (typeof window.addKeyValueRow_id_config === 'function') {{
                        window.addKeyValueRow_id_config();
                        var rows = getConfigEditorRows();
                        return rows ? rows.lastElementChild : null;
                    }}
                    return null;
                }}

                function setConfigRow(key, value) {{
                    var rows = getConfigEditorRows();
                    var updater = getConfigUpdater();
                    if (!rows || !updater) {{
                        return;
                    }}

                    var row = findConfigRow(key);
                    if (!value) {{
                        // Initial sync must preserve an explicitly empty frozen
                        // rule. Remove a row only when clearing an existing value.
                        if (row && row.querySelector('.kv-value').value) {{
                            row.remove();
                            updater();
                        }}
                        return;
                    }}

                    if (!row) {{
                        row = addConfigRow();
                    }}
                    if (!row) {{
                        return;
                    }}

                    var keyInput = row.querySelector('.kv-key');
                    var valueInput = row.querySelector('.kv-value');
                    if (!keyInput || !valueInput) {{
                        return;
                    }}

                    // Typing a URL often leaves both rules unchanged. Re-emitting their
                    // inputs would rebuild the preview and the advanced config editor.
                    if (keyInput.value === key && valueInput.value === value) return;
                    keyInput.value = key;
                    valueInput.value = value;
                    keyInput.dispatchEvent(new Event('input', {{ bubbles: true }}));
                    valueInput.dispatchEvent(new Event('input', {{ bubbles: true }}));
                    updater();
                }}

                function syncConfigEditor() {{
                    // Add submits the multiline fields directly. The crawl
                    // admin still uses its config editor to store these rules.
                    if (!{json.dumps(self.sync_config)}) return;
                    setConfigRow('URL_ALLOWLIST', allowlistField.value.trim());
                    setConfigRow('URL_DENYLIST', denylistField ? denylistField.value.trim() : '');
                }}

                function syncAllowlistFromUrls() {{
                    if (!{json.dumps(self.auto_update_allowlist)}) return;
                    if (!sameDomainOnly.checked && !subpathsOnly.checked) {{
                        if (allowlistField.value.trim() === lastAutoGeneratedAllowlist) {{
                            allowlistField.value = '';
                            allowlistField.dispatchEvent(new Event('change'));
                        }}
                        lastAutoGeneratedAllowlist = '';
                        return;
                    }}

                    var seen = Object.create(null);
                    var domains = [];
                    var paths = [];
                    sourceField.value.split(/\\n+/).forEach(function(line) {{
                        var url = extractUrl(line);
                        if (!url) {{
                            return;
                        }}
                        try {{
                            var parsed = new URL(url);
                            var domain = String(parsed.hostname || '').toLowerCase();
                            if (!domain || seen[domain]) {{
                                domain = '';
                            }}
                            if (domain) {{
                                seen[domain] = true;
                                domains.push(domain);
                            }}
                            if (subpathsOnly.checked) {{
                                var pathname = getSubpathPrefix(parsed);
                                var hostAndPort = String(parsed.host || parsed.hostname || '').toLowerCase();
                                var pathKey = hostAndPort + pathname;
                                if (!hostAndPort || seen[pathKey]) {{
                                    return;
                                }}
                                seen[pathKey] = true;
                                paths.push({{ host: hostAndPort, path: pathname }});
                            }}
                        }} catch (error) {{
                            return;
                        }}
                    }});
                    lastAutoGeneratedAllowlist = subpathsOnly.checked ? buildSubpathRegex(paths) : buildHostRegex(domains);
                    allowlistField.value = lastAutoGeneratedAllowlist;
                    allowlistField.dispatchEvent(new Event('change'));
                }}

                sameDomainOnly.addEventListener('change', syncAllowlistFromUrls);
                subpathsOnly.addEventListener('change', syncAllowlistFromUrls);
                sourceField.addEventListener('input', syncAllowlistFromUrls);
                sourceField.addEventListener('change', syncAllowlistFromUrls);
                allowlistField.addEventListener('input', syncConfigEditor);
                allowlistField.addEventListener('change', syncConfigEditor);
                if (denylistField) {{
                    denylistField.addEventListener('input', syncConfigEditor);
                    denylistField.addEventListener('change', syncConfigEditor);
                }}

                if (document.readyState === 'loading') {{
                    document.addEventListener('DOMContentLoaded', syncConfigEditor, {{ once: true }});
                }} else {{
                    syncConfigEditor();
                }}
            }})();
            </script>
        </div>
        ''')

    def value_from_datadict(self, data, files, name):
        return {
            "allowlist": data.get(f"{name}_allowlist", ""),
            "denylist": data.get(f"{name}_denylist", ""),
            "same_domain_only": data.get(f"{name}_same_domain_only") in ("1", "on", "true"),
            "subpaths_only": data.get(f"{name}_subpaths_only") in ("1", "on", "true"),
            "only_new": data.get(f"{name}_only_new") in ("1", "on", "true"),
        }


class InlineTagEditorWidget(TagEditorWidget):
    """
    Inline version of TagEditorWidget for use in list views.
    Includes AJAX save functionality for immediate persistence.
    """

    def __init__(self, attrs=None, snapshot_id=None, editable=True):
        super().__init__(attrs, snapshot_id)
        self.snapshot_id = snapshot_id
        self.editable = editable

    def render(self, name, value, attrs=None, renderer=None, snapshot_id=None):
        """Render inline tag editor with AJAX save."""
        # Use snapshot_id from __init__ or from render call
        snapshot_id = snapshot_id or self.snapshot_id

        from archivebox.core.models import Tag

        if isinstance(value, (BaseManager, QuerySet)):
            tags = value.all()
        elif isinstance(value, (list, tuple)) and value and isinstance(value[0], Tag):
            tags = value
        else:
            tags = ()

        widget_id_raw = f"inline_tags_{snapshot_id}" if snapshot_id else (attrs.get("id", name) if attrs else name)
        widget_id = self._normalize_id(widget_id_raw)

        # Each pill already carries the tag identity. The editor reads those
        # pills on interaction, so the list needs no duplicate JSON for editing.
        pills = []
        for tag in sorted(tags, key=lambda tag: tag.name.lower()):
            tag_name = self._escape(tag.name)
            remove_button = '<button type="button" class="tag-remove-btn">&times;</button>' if self.editable else ""
            pills.append(
                f'<span class="tag-pill" data-tag="{tag_name}" data-tag-id="{tag.pk}" style="{tag_color_style(tag.name)}">'
                f'<a href="/admin/core/snapshot/?tags__id__exact={tag.pk}" class="tag-link" title="{tag_name}">{tag_name}</a>'
                f"{remove_button}</span>",
            )

        input_html = ""
        if self.editable:
            input_html = (
                f'<input type="text" id="{widget_id}_input" class="tag-inline-input-sm" list="{widget_id}_datalist" '
                'placeholder="+" autocomplete="off" data-1p-ignore data-inline-tag-input="1" data-tag-suggestions="/api/v1/core/tags/autocomplete/">'
                f'<datalist id="{widget_id}_datalist"></datalist>'
            )

        readonly_class = "" if self.editable else " readonly"
        html = (
            f'<span id="{widget_id}_container" class="tag-editor-inline{readonly_class}" '
            f'data-snapshot-id="{escape(str(snapshot_id))}" data-readonly="{int(not self.editable)}">'
            f'<span id="{widget_id}_pills" class="tag-pills-inline">{"".join(pills)}</span>{input_html}</span>'
        )
        return mark_safe(html)
