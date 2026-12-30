const archiveboxAdminJQuery = (window.django && window.django.jQuery) || window.jQuery;
const $ = archiveboxAdminJQuery;
if ($) {
    window.$ = $;
    $.fn.reverse = [].reverse;
}

// hide images that fail to load
document.querySelector('body').addEventListener('error', function (e) {
    e.target.style.opacity = 0;
}, true)

// setup timezone
window.TIME_ZONE = document.body.dataset.timeZone

// List rows and snapshot inlines show the shorthand. Fetch the recorded
// environment only for the result whose replay command was requested.
document.addEventListener('click', async (event) => {
    const button = event.target.closest('button[data-command-url]')
    if (!button) return
    const command = fetch(button.dataset.commandUrl, {redirect: 'error'}).then(async response => {
        if (!response.ok) throw new Error(response.statusText)
        const {command} = await response.json()
        // Only inline replay previews have a shorthand next to the button.
        const preview = button.nextElementSibling
        if (preview?.matches('code')) preview.title = command
        return command
    })
    const label = button.textContent
    try {
        // Safari needs the clipboard write to start during the click, before the fetch completes.
        if (navigator.clipboard?.write && window.ClipboardItem) {
            const text = command.then(value => new Blob([value], {type: 'text/plain'}))
            await navigator.clipboard.write([new ClipboardItem({'text/plain': text})])
        } else if (navigator.clipboard?.writeText) {
            await navigator.clipboard.writeText(await command)
        } else {
            const input = document.createElement('textarea')
            input.value = await command
            document.body.appendChild(input)
            input.select()
            const copied = document.execCommand('copy')
            input.remove()
            if (!copied) throw new Error('Copy failed')
        }
        button.textContent = 'Copied'
    } catch {
        button.textContent = 'Retry'
    }
    setTimeout(() => { button.textContent = label }, 1500)
})

window.setCookie = function(name, value, days) {
    let expires = ""
    if (days) {
        const date = new Date()
        date.setTime(date.getTime() + (days*24*60*60*1000))
        expires = "; expires=" + date.toUTCString()
    }
    document.cookie = name + "=" + (value || "")  + expires + "; path=/"
}

function setTimeOffset() {
    if (window.GMT_OFFSET) return
    window.GMT_OFFSET = -(new Date).getTimezoneOffset()
    window.setCookie('GMT_OFFSET', window.GMT_OFFSET, 365)
}

// Controls are server-rendered; initialization only attaches their behavior.
function fix_actions(container) {
    if (!container.querySelector('.action-buttons') || container.dataset.actionsReady) return
    container.dataset.actionsReady = '1'

    function flushPendingActionTags() {
        const tagContainer = container.querySelector('.actions-tags')
        const input = tagContainer?.querySelector('.tag-inline-input')
        const hidden = tagContainer?.querySelector('input[type="hidden"][name="tags"]')
        const pending = (input?.value || '').trim()
        if (!pending || !hidden) return
        const seen = new Set()
        const tags = (hidden.value ? hidden.value.split(',') : [])
            .concat(pending.split(','))
            .map((tag) => tag.trim())
            .filter((tag) => {
                const key = tag.toLowerCase()
                if (!tag || seen.has(key)) return false
                seen.add(key)
                return true
            })
        hidden.value = tags.join(',')
        input.value = ''
        hidden.dispatchEvent(new Event('input', { bubbles: true }))
        hidden.dispatchEvent(new Event('change', { bubbles: true }))
    }

    function submitAction(action, control) {
        const num_selected = (
            document.querySelector('.action-selected-count')?.textContent.split('/')[0].trim()
            || document.querySelector('.action-counter')?.textContent.split(' ')[0]
            || '0'
        )
        let message
        if (action === 'overwrite_snapshots') {
            const scope = control.closest('[data-tagged-snapshot-actions]')
                ? 'snapshots matching the selected tags' : num_selected + ' Snapshots'
            message = 'Are you sure you want to re-archive (overwrite) ' + scope + '?\n\n' +
                'This will delete all previously saved files from these Snapshots and re-archive them from scratch.\n\n'
        } else if (action === 'delete_snapshots') {
            message = 'Are you sure you want to permanently delete ' + num_selected + ' Snapshots?\n\n' +
                'They will be removed from your index, and all their Snapshot content on disk will be permanently deleted.'
        }
        if (message && !window.confirm(message)) {
            if (control.tagName === 'SELECT') control.value = ''
            return
        }
        if (action === 'add_tags' || action === 'remove_tags') flushPendingActionTags()
        window.djangoAdminChangeList.submitAction(container, action)
        document.querySelector('#logo').outerHTML = '<div class="loader"></div>'
    }

    container.querySelector('.action-tags-toggle')?.addEventListener('click', function() {
        const expanded = this.getAttribute('aria-expanded') !== 'true'
        this.setAttribute('aria-expanded', String(expanded))
        if (expanded) container.querySelector('.actions-tags-with-buttons input:not([type="hidden"])')?.focus()
    })
    window.djangoAdminChangeList.bindActionButtons(container, submitAction)
    container.addEventListener('change', function(event) {
        const control = event.target
        if (control.matches('.action-folder-select') && control.value !== '__choose__') {
            submitAction('move_to_folder', control)
        } else if (control.matches('.action-rearchive-select') && control.value) {
            submitAction(control.value, control)
        }
    })
    if (window.jQuery && window.jQuery.fn.select2) {
        window.jQuery('select[multiple]').select2();
    }
    window.djangoAdminChangeList.updateActionControlVisibility()
}
function setupSearchModeSelect() {
    const storageKey = 'archivebox-admin-search-mode'
    const params = new URLSearchParams(window.location.search)
    document.querySelectorAll('.search-mode-select').forEach(function(select) {
        if (select.dataset.searchModeReady) return
        select.dataset.searchModeReady = '1'
        const values = Array.from(select.options).map(option => option.value)
        const stored = localStorage.getItem(storageKey)
        if (!params.has('search_mode') && values.includes(stored)) {
            select.value = stored
            if ((params.get('q') || '').trim()) {
                params.set('search_mode', stored)
                params.delete('p')
                window.location.replace(window.location.pathname + '?' + params.toString() + window.location.hash)
                return
            }
        }
        select.addEventListener('change', function() {
            localStorage.setItem(storageKey, select.value)
            const search = select.closest('#changelist-search')
            if (search && search.dataset.embeddedSearch === '1') {
                window.djangoAdminChangeList.submitEmbeddedChangelistSearch(search)
                return
            }
            if (search && search.tagName === 'FORM' && document.activeElement === select) {
                search.requestSubmit()
            }
        })
    })
}
function setupChangelistFormHandlers() {
    const form = document.querySelector('#changelist-form')
    if (form && !form.dataset.archiveboxActionsReady) {
        form.dataset.archiveboxActionsReady = '1'
        form.addEventListener('change', function(event) {
            const input = event.target
            // Split tracks and papers share a single Django action input.
            // Keep their visible checkboxes out of counts and form submissions.
            if (input.matches('[data-snapshot-select]')) {
                const owner = document.getElementById(input.dataset.snapshotSelect)
                if (owner?.form === form && owner.checked !== input.checked) owner.click()
                return
            }
            if (input === form || input.matches('input.action-select')) {
                // Search refreshes dispatch a change on the form itself after
                // restoring the selected snapshot IDs, including select-across.
                const selector = input === form ? '[data-snapshot-select]' :
                    input.id ? `[data-snapshot-select="${CSS.escape(input.id)}"]` : null
                if (selector) form.querySelectorAll(selector).forEach(box => {
                    box.checked = document.getElementById(box.dataset.snapshotSelect)?.checked || false
                    box.closest('.card')?.classList.toggle('selected-card', box.checked)
                })
            }
            if (input.matches('.card input.action-select, [data-snapshot-rows] input.action-select')) {
                input.closest('.card')?.classList.toggle('selected-card', input.checked)
                if (!input.checked) {
                    const selectAcross = form.querySelector('div.actions input.select-across')
                    if (selectAcross) selectAcross.value = '0'
                }
            }
            window.djangoAdminChangeList.updateActionControlVisibility()
        })
    }
}
function fixInlineAddRow() {
    $('#id_snapshottag-MAX_NUM_FORMS').val('1000')
    $('.add-row').show()
}

function selectSnapshotIfHotlinked() {
    // if we arrive at the index with a url like ??id__startswith=...
    // we were hotlinked here with the intention of making it easy for the user to perform some
    // actions on the given snapshot. therefore we should preselect the snapshot to save them a click
    if (window.location.search.startsWith('?')) {
        const result_checkboxes = [...document.querySelectorAll('#result_list .action-checkbox input[type=checkbox]')]
        if (result_checkboxes.length === 1) {
            result_checkboxes[0].click()
        }
    }
}
window.archiveboxInitAdminChangelist = function() {
    if (window.archiveboxInitLibraryRows) window.archiveboxInitLibraryRows()
    window.archiveboxCloseFilesIconPile?.()
    document.querySelectorAll('div.actions').forEach(fix_actions)
    if ($) fixInlineAddRow()
    window.djangoAdminChangeList.updateActionControlVisibility()
    window.djangoAdminChangeList.setupActionSummary()
    window.archiveboxInitLibraryMenus?.(document)
    setupSearchModeSelect()
    window.djangoAdminChangeList.setupEmbeddedChangelistSearch()
    setupChangelistFormHandlers()
    selectSnapshotIfHotlinked()
}
if ($) {
    $(document).ready(function() {
        window.archiveboxInitAdminChangelist()
        setTimeOffset()
    })
} else {
    document.addEventListener('DOMContentLoaded', function() {
        window.archiveboxInitAdminChangelist()
        setTimeOffset()
    })
}
