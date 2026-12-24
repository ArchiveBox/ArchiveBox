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
        button.nextElementSibling.title = command
        return command
    })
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
    setTimeout(() => { button.textContent = 'Copy' }, 1500)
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
        const actionInput = container.querySelector('select[name=action]')
        actionInput.value = action
        actionInput.dispatchEvent(new Event('change', { bubbles: true }))
        container.closest('form').querySelector('button[name="index"]').click()
        document.querySelector('#logo').outerHTML = '<div class="loader"></div>'
    }

    container.querySelector('.action-tags-toggle')?.addEventListener('click', function() {
        const expanded = this.getAttribute('aria-expanded') !== 'true'
        this.setAttribute('aria-expanded', String(expanded))
        if (expanded) container.querySelector('.actions-tags-with-buttons input:not([type="hidden"])')?.focus()
    })
    container.querySelectorAll('button[data-admin-action]').forEach(function(button) {
        button.addEventListener('click', function(event) {
            event.preventDefault()
            event.stopPropagation()
            submitAction(button.dataset.adminAction, button)
        })
    })
    container.addEventListener('change', function(event) {
        const control = event.target
        if (control.matches('.action-folder-select') && control.value !== '__choose__') {
            submitAction('move_to_folder', control)
        } else if (control.matches('.action-rearchive-select') && control.value) {
            submitAction(control.value, control)
        } else if (control.matches('.action-permissions-select') && control.value) {
            let permissionsInput = container.querySelector('input[name=permissions]')
            if (!permissionsInput) {
                permissionsInput = document.createElement('input')
                permissionsInput.type = 'hidden'
                permissionsInput.name = 'permissions'
                container.append(permissionsInput)
            }
            permissionsInput.value = control.value
            submitAction(control.dataset.adminAction, control)
        }
    })
    if (window.jQuery && window.jQuery.fn.select2) {
        window.jQuery('select[multiple]').select2();
    }
    updateActionControlVisibility()
}
function updateActionControlVisibility() {
    const selectAcross = document.querySelector('div.actions input.select-across')?.value === '1'
    const checked = selectAcross
        ? Number(document.querySelector('.action-summary')?.dataset.resultCount || 0)
        : document.querySelectorAll('#changelist-form input.action-select:checked').length
    document.querySelectorAll('.action-buttons, .actions-tags-with-buttons').forEach(function(el) {
        el.hidden = checked === 0
    })
    if (!checked) document.querySelectorAll('.action-folder-select').forEach(function(el) { el.value = '__choose__' })
    if (!checked) document.querySelectorAll('.action-tags-toggle').forEach(function(el) { el.setAttribute('aria-expanded', 'false') })
}
function compactCount(count) {
    if (count < 1000) return String(count)
    if (count < 10000) return `${Math.ceil(count / 100) / 10}k`
    if (count < 999500) return `${Math.round(count / 1000)}k`
    return `${Math.round(count / 100000) / 10}M`
}

function setupActionSummary() {
    const summary = document.querySelector('.action-summary')
    if (!summary || summary.dataset.summaryReady) return
    summary.dataset.summaryReady = '1'
    const selectedCount = summary.querySelector('.action-selected-count')
    const selectedCurrent = summary.querySelector('.action-selected-current')
    const pageSelect = summary.querySelector('.action-page-select')
    const counter = summary.querySelector('.action-counter')
    const formatter = new Intl.NumberFormat()
    const selectAllParam = '_archivebox_select_all'
    const mobileButton = summary.querySelector('.snapshot-count-toggle')
    const mobileMenu = mobileButton?.popoverTargetElement
    const getSelectedCount = function() {
        const selectAcross = document.querySelector('div.actions input.select-across')?.value === '1'
        if (selectAcross) {
            return Number(summary.dataset.resultCount || 0)
        }
        return document.querySelectorAll('#changelist-form input.action-select:checked').length
    }
    const selectCurrentResultsWithDjango = function() {
        const allToggle = document.getElementById('action-toggle')
        const questionLink = summary.querySelector('.question a')
        const selectAcross = document.querySelector('div.actions input.select-across')
        const pageCount = Number(summary.dataset.pageCount || 0)
        const resultCount = Number(summary.dataset.resultCount || pageCount)

        if (allToggle) {
            if (!allToggle.checked) {
                allToggle.click()
            }
            if (questionLink && resultCount > pageCount) {
                questionLink.click()
            }
            if (selectAcross) selectAcross.value = '1'
            return true
        }

        document.querySelectorAll('#changelist-form input.action-select').forEach(function(checkbox) {
            if (!checkbox.checked) {
                checkbox.checked = true
                checkbox.dispatchEvent(new Event('change', { bubbles: true }))
            }
            const card = checkbox.closest('.card')
            if (card) {
                card.classList.add('selected-card')
            }
        })
        if (selectAcross) {
            selectAcross.value = '1'
        }
        return false
    }
    const selectCurrentPageWithDjango = function() {
        const allToggle = document.getElementById('action-toggle')

        if (allToggle) {
            if (!allToggle.checked) {
                allToggle.click()
            }
            return true
        }

        const selectAcross = document.querySelector('div.actions input.select-across')
        if (selectAcross) selectAcross.value = '0'
        document.querySelectorAll('#changelist-form input.action-select').forEach(function(checkbox) {
            if (!checkbox.checked) {
                checkbox.checked = true
                checkbox.dispatchEvent(new Event('change', { bubbles: true }))
            }
            const card = checkbox.closest('.card')
            if (card) {
                card.classList.add('selected-card')
            }
        })
        return false
    }
    const selectAllRowsWithDjango = function() {
        const resultCount = Number(summary.dataset.resultCount || 0)
        const fullResultCount = Number(summary.dataset.fullResultCount || resultCount)
        if (fullResultCount > resultCount) {
            const url = new URL(window.location.href)
            url.search = '?' + selectAllParam + '=1'
            window.location.href = url.toString()
            return
        }
        selectCurrentResultsWithDjango()
    }
    const update = function() {
        if (!counter) return
        const selectAcross = document.querySelector('div.actions input.select-across')?.value === '1'
        const selected = getSelectedCount()
        const pageCount = Number(summary.dataset.pageCount || 0)
        const selectedLimit = selectAcross ? Number(summary.dataset.resultCount || pageCount) : pageCount
        if (selectedCurrent && pageSelect) {
            selectedCurrent.textContent = selectAcross && summary.dataset.countExact === 'false' ? 'All' : formatter.format(selected)
            pageSelect.textContent = selectAcross && summary.dataset.countExact === 'false' ? 'matching' : formatter.format(selectedLimit)
        } else if (selectedCount) {
            selectedCount.textContent = formatter.format(selected) + ' / ' + formatter.format(selectedLimit) + ' selected'
        }
        summary.classList.toggle('action-summary-has-selection', selected > 0)
        summary.classList.toggle('action-summary-select-across', selectAcross)
        const totalCount = summary.querySelector('.action-total-count')
        if (totalCount) {
            totalCount.hidden = false
        }
        if (mobileMenu) {
            // Cached totals and streaming lower bounds are presentation only.
            // select_across remains Django's authority for selecting unseen rows.
            const matches = Number(summary.dataset.displayCount || summary.dataset.resultCount || 0)
            const exact = summary.dataset.countExact === 'true'
            const all = selectAcross || (exact && selected > 0 && selected === Number(summary.dataset.resultCount))
            mobileButton.classList.toggle('has-selection', selected > 0)
            mobileButton.classList.toggle('all-selected', all)
            mobileButton.querySelector('[data-mobile-count]').textContent =
                (selected && !all ? compactCount(selected) + '/' : '') + compactCount(matches)
            const qualifier = exact ? '' : summary.dataset.countCached === 'true' ? 'approximately ' : 'at least '
            const description = `${qualifier}${formatter.format(matches)} matches`
            mobileButton.setAttribute('aria-label', `${all ? 'All matches selected; ' : selected ? formatter.format(selected) + ' selected; ' : ''}${description}. ${selectedCount ? 'Selection and filters' : 'Filters'}`)
            mobileButton.title = mobileButton.getAttribute('aria-label')
            if (!selectedCount) return
            mobileMenu.querySelector('[data-selection="none"]').hidden = !selected && !selectAcross
            mobileMenu.querySelector('[data-select-matches]').textContent = `Select all ${formatter.format(matches)} matches`
            mobileMenu.querySelector('[data-select-page]').textContent = `Select all ${formatter.format(pageCount)} on this page only`
            mobileMenu.querySelector('[data-selection="matches"]').disabled = !matches
            mobileMenu.querySelector('[data-selection="page"]').disabled = !pageCount
        }
        updateActionControlVisibility()
    }
    mobileMenu?.addEventListener('click', function(event) {
        const item = event.target.closest('[data-selection]')
        if (!item) return
        event.preventDefault()
        const command = item.dataset.selection
        if (command === 'none' || command === 'page') {
            // Going from all matches to this page must clear select_across even
            // when every visible checkbox was already checked. Use Django's
            // clear link first so its counter and lastChecked state stay in sync.
            if (document.getElementById('action-toggle')) summary.querySelector('.clear a')?.click()
            const across = document.querySelector('div.actions input.select-across')
            if (across) across.value = '0'
            document.querySelectorAll('#changelist-form input.action-select:checked').forEach(box => {
                box.checked = false
                box.dispatchEvent(new Event('change', {bubbles: true}))
                box.closest('.card')?.classList.remove('selected-card')
            })
            const toggle = document.getElementById('action-toggle')
            if (toggle) toggle.checked = false
            if (command === 'page') selectCurrentPageWithDjango()
        } else if (command === 'matches') {
            selectCurrentResultsWithDjango()
        } else if (command === 'filters') {
            if (document.body.classList.contains('filters-collapsed')) document.getElementById('changelist-toolbar-filter-toggle')?.click()
        } else if (command === 'reset') {
            const url = new URL(location.href)
            // Keep presentation choices; remove search, scopes and pagination.
            url.hash = ''
            const keep = new Set(['o', 'ot', 'view', 'sidebar', 'sidebar_sort', 'search_mode'])
            for (const key of [...url.searchParams.keys()]) if (!keep.has(key)) url.searchParams.delete(key)
            location.assign(url.href)
        }
        mobileMenu.hidePopover()
        update()
    })
    new MutationObserver(update).observe(counter, { childList: true, characterData: true, subtree: true })
    document.querySelector('#changelist-form')?.addEventListener('change', function() {
        window.setTimeout(update, 0)
    })
    summary.addEventListener('click', function(event) {
        const pageSelect = event.target.closest('.action-page-select')
        const explicitSelectAll = event.target.closest('.action-total-select, .action-total-count .question a')
        const totalReset = event.target.closest('.action-total-reset')
        if (pageSelect || explicitSelectAll || (totalReset && getSelectedCount() === 0)) {
            event.preventDefault()
            if (pageSelect) {
                selectCurrentPageWithDjango()
            } else if (totalReset) {
                selectAllRowsWithDjango()
            } else {
                selectCurrentResultsWithDjango()
            }
        }
        window.setTimeout(update, 0)
    })
    if (new URLSearchParams(window.location.search).get(selectAllParam) === '1') {
        const cleanUrl = new URL(window.location.href)
        cleanUrl.searchParams.delete(selectAllParam)
        window.history.replaceState(null, '', cleanUrl.toString())
        window.setTimeout(function() {
            selectAllRowsWithDjango()
            update()
        }, 0)
    }
    window.archiveboxInitLibraryMenus?.(document)
    update()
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
                submitEmbeddedChangelistSearch(search)
                return
            }
            if (search && search.tagName === 'FORM' && document.activeElement === select) {
                search.requestSubmit()
            }
        })
    })
}
function submitEmbeddedChangelistSearch(search) {
    const params = new URLSearchParams(window.location.search)
    search.querySelectorAll('[name]').forEach(function(input) {
        const value = (input.value || '').trim()
        if (value) {
            params.set(input.name, value)
        } else {
            params.delete(input.name)
        }
    })
    params.delete('p')
    const query = params.toString()
    window.location.href = window.location.pathname + (query ? '?' + query : '') + window.location.hash
}
function setupEmbeddedChangelistSearch() {
    document.querySelectorAll('#changelist-search[data-embedded-search="1"]').forEach(function(search) {
        if (search.dataset.searchReady) return
        search.dataset.searchReady = '1'
        search.querySelector('.changelist-search-submit')?.addEventListener('click', function() {
            submitEmbeddedChangelistSearch(search)
        })
        search.querySelector('#searchbar')?.addEventListener('keydown', function(event) {
            if (event.key === 'Enter') {
                event.preventDefault()
                submitEmbeddedChangelistSearch(search)
            }
        })
    })
}
function setupSnapshotPermissionsQuickEdit() {
    if (document.body.dataset.snapshotPermissionsReady) return
    document.body.dataset.snapshotPermissionsReady = '1'
    let active
    function closeMenu(restoreFocus = false) {
        if (!active) return
        const {wrapper, menu, toggle, previous, pending} = active
        active = previous
        if (menu.hasAttribute('popover')) menu.remove()
        else menu.hidden = true
        if (previous) {
            previous.menu.inert = false
            previous.menu.querySelector('[data-share-close]').focus({preventScroll:true})
            // Escape can close the parent while its grant is still being saved.
            const refresh = () => loadSharing(previous.wrapper, previous.menu)
            return Promise.resolve(pending).then(refresh, refresh).catch(() => { if (active === previous) closeMenu(true) })
        }
        wrapper.classList.remove('is-open')
        toggle.setAttribute('aria-expanded', 'false')
        if (restoreFocus) toggle.focus({preventScroll: true})
    }
    function positionMenu() {
        if (!active?.menu.hasAttribute('popover')) return
        const {menu, toggle} = active
        const r = toggle.getBoundingClientRect()
        if (!r.width || r.bottom < 0 || r.top > innerHeight) return closeMenu()
        if (active.previous) {
            const child = active.previous.menu.getBoundingClientRect()
            menu.style.top = Math.max(6, Math.min(child.top + 40, innerHeight - menu.offsetHeight - 6)) + 'px'
            menu.style.left = Math.max(6, Math.min(child.left + 20, innerWidth - menu.offsetWidth - 6)) + 'px'
            return
        }
        if (active.anchor) {
            // The sidebar can be narrower than Share. Clamp the bubble to
            // the viewport but keep its caret centered on the action button.
            const left = Math.max(6, Math.min(r.right + 8, innerWidth - 6) - menu.offsetWidth)
            const below = innerHeight - r.bottom - 15
            const above = r.top - 15
            const up = menu.querySelector('.share-body').scrollHeight + 2 > below && above > below
            menu.dataset.placement = up ? 'above' : 'below'
            menu.style.setProperty('--share-height', (up ? above : below) - 2 + 'px')
            menu.style.setProperty('--share-caret', r.left + r.width / 2 - left - 1 + 'px')
            menu.style.left = left + 'px'
            menu.style.top = (up ? r.top - menu.offsetHeight - 9 : r.bottom + 9) + 'px'
            return
        }
        const top = r.bottom + 6 + menu.offsetHeight <= innerHeight ? r.bottom + 6 : r.top - menu.offsetHeight - 6
        menu.style.top = Math.max(6, top) + 'px'
        menu.style.left = Math.max(6, Math.min(r.left, innerWidth - menu.offsetWidth - 6)) + 'px'
    }
    function showLink(menu, url) {
        const link = menu.querySelector('.share-link')
        link.hidden = !url
        link.querySelector('input').value = url ? new URL(url, location.href).href : ''
        link.querySelector('button span').textContent = 'Copy link'
        positionMenu()
    }
    async function save(wrapper, fields) {
        const csrf = document.querySelector('input[name="csrfmiddlewaretoken"]').value
        const response = await fetch(wrapper.dataset.permissionsUrl, {
            method: 'POST', redirect: 'error', headers: {'X-CSRFToken': csrf},
            body: new URLSearchParams({...fields, csrfmiddlewaretoken: csrf}),
        })
        if (!response.ok) throw new Error()
        return response.json()
    }
    // Display the choices and the people they refer to together, including on slow connections.
    async function showSharing(wrapper, menu, focus) {
        try {
            await loadSharing(wrapper, menu)
        } catch {
            menu.querySelector('[role=menu]').remove()
            menu.querySelector('[role=status]').textContent = 'Could not load sharing settings.'
        }
        if (menu !== active?.menu) return
        menu.showPopover()
        positionMenu()
        if (focus) menu.querySelector('.is-active')?.focus({preventScroll:true})
    }
    async function loadSharing(wrapper, menu) {
        const response = await fetch(wrapper.dataset.permissionsUrl, {redirect: 'error'})
        if (!response.ok) throw new Error()
        const data = await response.json()
        if (menu !== active?.menu) return
        // Refresh only the inherited roles when returning, preserving the child's draft email and controls.
        if (active.renderPeople) return active.renderPeople(data.inherited)
        wrapper.dataset.currentPermissions = data.permissions
        markSelection(menu, data.permissions)
        showLink(menu, data.url)
        const caption = menu.querySelector('.share-scope')
        if (data.folder && caption) {
            shareHeading(menu, 'folders', data.folder.name)
            if (data.folder.is_container) caption.textContent = 'Includes child folders and snapshots stored in them. Smart folders show only matches each person can view.'
            else caption.remove()
            menu.querySelector('.share-edit-snapshots')?.setAttribute('href', active.anchor?.href || data.folder.url)
        }
        const select = menu.querySelector('.snapshot-owner select')
        for (const user of data.users) if (user.is_staff || String(user.id) === data.owner) select.append(new Option(user.username, user.id))
        const people = menu.querySelector('.share-people')
        const add = Object.assign(document.createElement('select'), {className:'share-add', ariaLabel:'Add person'})
        function renderPeople(inherited = data.inherited) {
            data.inherited = inherited
            people.replaceChildren()
            add.remove()
            add.replaceChildren(new Option('+ Add person', ''))
            if (emailRow) add.append(new Option('Email…', 'email'))
            for (const user of data.users) {
                if (String(user.id) === data.owner) continue
                const source = data.inherited[user.id]
                const direct = data.write.includes(user.id) ? 'write' : data.read.includes(user.id) ? 'read' : ''
                if (!source && !direct) {
                    add.append(new Option(user.username, user.id))
                    continue
                }
                const row = document.createElement('label')
                const name = document.createElement('span')
                name.append(menu.querySelector('.snapshot-owner svg').cloneNode(true), user.username)
                const role = Object.assign(document.createElement('select'), {ariaLabel:'Access for ' + user.username})
                // An inherited role is a floor. A direct grant can still be removed even when the parent outranks it.
                if (!user.is_staff || source?.access !== 'write') role.append(new Option('Viewer', 'read'))
                if (user.is_staff) role.append(new Option('Editor', 'write'))
                role.value = user.is_staff && (direct === 'write' || source?.access === 'write') ? 'write' : 'read'
                if (direct && !(source?.access === 'read' && role.value === 'write')) role.append(new Option(source ? 'Remove direct access' : 'Remove', 'remove'))
                role.onchange = () => changeAccess(user.id, source && role.value === 'read' ? 'remove' : role.value)
                row.append(name, role)
                if (source) {
                    role.disabled = role.length === 1
                    const arrow = Object.assign(document.createElement('button'), {type:'button', disabled:!source.url})
                    arrow.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 19 19 5M6 5h13v13"/></svg>'
                    arrow.ariaLabel = arrow.title = 'Inherited from ' + (source.name || 'parent folder')
                    arrow.dataset.permissionsUrl = source.url
                    arrow.onclick = event => {
                        event.stopPropagation()
                        menu.inert = true
                        openShare(active.toggle, arrow.cloneNode(), null, active)
                    }
                    role.before(arrow)
                }
                people.append(row)
            }
            add.onchange = () => {
                if (add.value === 'email') {
                    add.remove()
                    emailRow.hidden = false
                    menu.querySelector('[role=status]').textContent = ''
                    positionMenu()
                    emailRow.querySelector('input').focus()
                } else if (add.value) changeAccess(Number(add.value), 'read')
            }
            if (wrapper.dataset.currentPermissions !== 'private') data.invitations = []
            for (const invitation of data.invitations) {
                const row = document.createElement('label')
                const email = Object.assign(document.createElement('span'), {textContent: invitation.email, title: invitation.email})
                const cancel = Object.assign(document.createElement('button'), {type:'button', textContent:'Revoke'})
                cancel.setAttribute('aria-label', 'Revoke invitation for ' + invitation.email)
                cancel.onclick = async () => {
                    cancel.disabled = true
                    try {
                        await save(wrapper, {cancel_invitation: invitation.id})
                        data.invitations = data.invitations.filter(item => item.id !== invitation.id)
                        menu.querySelector('[role=status]').textContent = ''
                        renderPeople()
                    } catch {
                        cancel.disabled = false
                        menu.querySelector('[role=status]').textContent = 'Could not revoke invitation.'
                    }
                }
                row.append(email, cancel)
                people.append(row)
            }
            if (add.options.length > 1 && (!emailRow || emailRow.hidden)) people.after(add)
            const alone = !people.childElementCount && add.options.length === 1
            menu.querySelector('[data-permissions="private"] small').textContent = alone ? 'Owner only' : 'Only the users below'
            positionMenu()
        }
        async function changeAccess(recipient, access) {
            const status = menu.querySelector('[role=status]')
            status.textContent = ''
            for (const control of [add, ...people.querySelectorAll('select, button')]) control.disabled = true
            try {
                active.pending = save(wrapper, {recipient, access})
                await active.pending
                for (const role of ['read', 'write']) {
                    data[role] = data[role].filter(id => id !== recipient)
                    if (role === access) data[role].push(recipient)
                }
            } catch {
                status.textContent = 'Could not save access.'
            }
            add.disabled = false
            renderPeople()
        }
        const emailRow = menu.querySelector('.share-email')
        if (emailRow) {
            const send = emailRow.querySelector('[data-send-email]')
            const cancel = emailRow.querySelector('[data-cancel-email]')
            const address = emailRow.querySelector('input')
            function closeEmail() {
                address.value = ''
                emailRow.hidden = true
                renderPeople()
                add.focus()
            }
            cancel.onclick = closeEmail
            const status = menu.querySelector('[role=status]')
            address.onkeydown = event => {
                if (event.key === 'Enter') {
                    event.preventDefault()
                    send.click()
                }
            }
            send.onclick = async () => {
                address.required = true
                if (!address.reportValidity()) return
                const email = address.value.trim()
                cancel.disabled = send.disabled = address.disabled = true
                status.textContent = 'Sending…'
                try {
                    const result = await save(wrapper, {email})
                    if (result.invitation) {
                        data.invitations = data.invitations.filter(item => item.email.toLowerCase() !== email.toLowerCase())
                        data.invitations.push({id: result.invitation, email})
                    }
                    status.textContent = result.invitation ? 'Invitation sent' : 'Link sent'
                    closeEmail()
                } catch {
                    status.textContent = 'Could not send email.'
                } finally {
                    cancel.disabled = send.disabled = address.disabled = false
                    positionMenu()
                }
            }
        }
        active.renderPeople = renderPeople
        renderPeople()
        select.value = data.owner
        select.closest('.snapshot-owner').hidden = false
        select.addEventListener('change', async () => {
            const target = select.selectedOptions[0]
            if (!target || select.value === data.owner) return
            if (!window.confirm('Transfer ownership to ' + target.text + '?')) {
                select.value = data.owner
                return
            }
            select.disabled = true
            try {
                const saved = await save(wrapper, {owner: select.value})
                if (saved.owner !== select.value) throw new Error()
                if (active?.menu === menu) closeMenu(true)
            } catch {
                select.value = data.owner
                select.disabled = false
                menu.querySelector('[role=status]').textContent = 'Could not transfer ownership.'
            }
        })
    }
    function markSelection(menu, permissions) {
        const send = menu.querySelector('[data-send-email]')
        if (send) send.textContent = permissions === 'private' ? 'Invite' : 'Send link'
        for (const button of menu.querySelectorAll('.snapshot-permissions-menu-item')) {
            const selected = button.dataset.permissions === permissions
            button.classList.toggle('is-active', selected)
            button.setAttribute('aria-checked', selected)
        }
    }
    document.addEventListener('archivebox:share', event => {
        while (active) closeMenu()
        openShare(event.target, event.detail.share, event.detail.link)
    })
    function shareHeading(menu, mode, name) {
        const heading = menu.querySelector('.share-heading > span')
        const icon = mode === 'folders' ? '<path d="M3 7a2 2 0 0 1 2-2h5l2 2h7a2 2 0 0 1 2 2v10H3Z"/>'
            : mode === 'tags' ? '<use href="#library-tag"/>'
            : '<circle cx="10" cy="10" r="7"/><path d="m15 15 6 6"/>'
        heading.insertAdjacentHTML('beforeend', ': <svg aria-hidden="true" viewBox="0 0 24 24">' + icon + '</svg> ')
        heading.append(Object.assign(document.createElement('span'), {textContent: name}))
    }
    function openShare(toggle, wrapper, link, previous) {
        const template = document.querySelector('template[data-sidebar-share-menu]') || document.querySelector('template[data-snapshot-permissions-menu]')
        const menu = template.content.firstElementChild.cloneNode(true)
        // Keep the row's :has(:popover-open) styling after the actions
        // menu closes so the trigger stays visible when the pointer moves.
        const host = previous?.menu || toggle.closest('.folder-row-actions')
        host.after(menu)
        active = {toggle, wrapper, menu, anchor: link, previous}
        if (wrapper.dataset.permissionsUrl) {
            menu.querySelector('[data-permissions="unlisted"]')?.remove()
            return showSharing(wrapper, menu, true)
        }
        // A nested folder's title is its path. Show the same short label as the sidebar.
        shareHeading(menu, link.closest('#folder-sidebar').dataset.mode, link.querySelector('[data-folder-label]')?.textContent || link.title)
        // A filter shares a view with the recipient's existing Django permissions.
        menu.querySelector('[role=menu]').remove()
        menu.querySelector('.share-email')?.remove()
        menu.querySelector('.share-scope').textContent = 'Only signed in users can see this view'
        menu.querySelector('.share-edit-snapshots')?.setAttribute('href', link.href)
        menu.showPopover()
        showLink(menu, link.href)
        menu.querySelector('[data-copy-link]').focus({preventScroll:true})
    }
    window.addEventListener('resize', positionMenu)
    document.addEventListener('scroll', positionMenu, true)
    document.addEventListener('keydown', event => {
        if (event.target.matches('.snapshot-row-permission') && ['Enter', ' '].includes(event.key)) {
            event.preventDefault()
            event.target.click()
            return
        }
        if (!active) return
        if (event.key === 'Escape' && !active.menu.querySelector('select:open')) {
            event.preventDefault()
            closeMenu(true)
            return
        }
        if (!event.target.matches('.snapshot-permissions-menu-item') || !['ArrowUp', 'ArrowDown', 'Home', 'End'].includes(event.key)) return
        event.preventDefault()
        const items = Array.from(active.menu.querySelectorAll('.snapshot-permissions-menu-item'))
        const index = items.indexOf(event.target)
        if (event.key === 'Home') items[0].focus()
        else if (event.key === 'End') items[items.length - 1].focus()
        else if (event.key === 'ArrowDown') items[(index + 1) % items.length].focus()
        else items[index > 0 ? index - 1 : items.length - 1].focus()
    })
    document.addEventListener('click', async event => {
        const toggle = event.target.closest('.snapshot-permissions-button, .snapshot-row-permission')
        if (toggle) {
            const same = active?.toggle === toggle
            while (active) closeMenu()
            // Compact rows already have a permission icon inside the date link.
            // Anchor to that icon without changing the size or position of the date.
            const compact = toggle.matches('.snapshot-row-permission')
            const wrapper = compact ? toggle.closest('tr')?.querySelector('.snapshot-permissions-quick') : toggle.closest('.snapshot-permissions-quick')
            if (!wrapper) return
            event.preventDefault()
            if (same) return
            let menu = wrapper.querySelector('.snapshot-permissions-menu')
            if (!menu) {
                const template = wrapper.closest('#changelist')?.querySelector(':scope > template[data-snapshot-permissions-menu]')
                menu = template?.content.firstElementChild?.cloneNode(true)
                if (!menu) return
                const host = compact ? toggle.closest('th, td') : wrapper
                host.append(menu)
            }
            active = {toggle, wrapper, menu}
            wrapper.classList.add('is-open')
            toggle.setAttribute('aria-expanded', 'true')
            menu.hidden = false
            if (menu.hasAttribute('popover')) showSharing(wrapper, menu, !event.detail)
            return
        }
        if (!active) return
        const {wrapper, menu} = active
        if (!menu.contains(event.target)) return closeMenu()
        if (event.target.closest('[data-share-close]')) return closeMenu(true)
        const copy = event.target.closest('[data-copy-link]')
        if (copy) {
            const field = menu.querySelector('.share-link input')
            try {
                await navigator.clipboard.writeText(field.value)
                copy.querySelector('span').textContent = 'Copied'
            } catch {
                field.select()
                if (document.execCommand('copy')) copy.querySelector('span').textContent = 'Copied'
            }
            return
        }
        if (event.target.matches('.share-link input')) event.target.select()
        const item = event.target.closest('.snapshot-permissions-menu-item')
        if (!item || wrapper.dataset.saving) return
        event.preventDefault()
        wrapper.dataset.saving = '1'
        try {
            const data = await save(wrapper, {permissions: item.dataset.permissions})
            wrapper.dataset.currentPermissions = data.permissions
            markSelection(menu, data.permissions)
            const svg = menu.querySelector('.is-active svg')
            const button = wrapper.querySelector('.snapshot-permissions-button')
            const compactIcon = wrapper.closest('tr')?.querySelector('.snapshot-row-permission')
            for (const icon of [button?.querySelector('.snapshot-permissions-icon'), compactIcon]) {
                if (icon && svg) icon.replaceChildren(svg.cloneNode(true))
            }
            if (compactIcon) {
                compactIcon.title = data.label
                compactIcon.setAttribute('aria-label', data.label)
            }
            if (button) {
                button.className = 'snapshot-permissions-button snapshot-permissions-' + data.permissions
                button.title = data.label
                button.setAttribute('aria-label', button.getAttribute('aria-label').split(':')[0] + ': ' + data.label)
            }
            if (active?.menu !== menu) return
            if (data.url && menu.hasAttribute('popover')) {
                showLink(menu, data.url)
                active.renderPeople?.()
            } else closeMenu(menu.contains(document.activeElement))
        } catch {
            const status = menu.querySelector('[role=status]')
            if (status) status.textContent = 'Could not update visibility.'
            else window.alert('Could not update visibility.')
        } finally {
            delete wrapper.dataset.saving
        }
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
            updateActionControlVisibility()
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
    updateActionControlVisibility()
    setupActionSummary()
    setupSearchModeSelect()
    setupEmbeddedChangelistSearch()
    setupChangelistFormHandlers()
    selectSnapshotIfHotlinked()
}
if ($) {
    $(document).ready(function() {
        window.archiveboxInitAdminChangelist()
        setupSnapshotPermissionsQuickEdit()
        setTimeOffset()
    })
} else {
    document.addEventListener('DOMContentLoaded', function() {
        window.archiveboxInitAdminChangelist()
        setupSnapshotPermissionsQuickEdit()
        setTimeOffset()
    })
}

document.addEventListener('keydown', event => {
    if (event.key === 'Enter' && event.target.matches('.permission-list input[type=search]')) event.preventDefault()
})
document.addEventListener('input', event => {
    if (!event.target.matches('.permission-list input[type=search]')) return
    const term = event.target.value.trim().toLowerCase()
    for (const row of event.target.closest('.permission-list').querySelectorAll('.permission-row')) {
        row.hidden = !row.textContent.toLowerCase().includes(term)
    }
})
