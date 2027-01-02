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

// Copy the shell-quoted text from the adjacent code element so the
// clipboard always matches the visible command, even when CSS truncates it.
document.addEventListener('click', async (event) => {
    const button = event.target.closest('button[data-copy-command]')
    if (!button) return
    const command = button.nextElementSibling.textContent
    const label = button.textContent
    try {
        if (navigator.clipboard?.writeText) {
            await navigator.clipboard.writeText(command)
        } else {
            const input = document.createElement('textarea')
            input.value = command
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

function submitAdminAction(container, action, control) {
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
    window.djangoAdminChangeList.submitAction(container, action)
    document.querySelector('#logo').outerHTML = '<div class="loader"></div>'
}

function setupChangelistFormHandlers() {
    const form = document.querySelector('#changelist-form')
    if (form && !form.dataset.archiveboxActionsReady) {
        form.dataset.archiveboxActionsReady = '1'
        if ($?.fn.select2) $(form).find('select[multiple]').select2()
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
    window.djangoAdminChangeList.initialize(submitAdminAction)
    if ($) fixInlineAddRow()
    window.archiveboxInitLibraryMenus?.(document)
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
