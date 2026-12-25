function setupSnapshotPermissionsQuickEdit() {
    if (document.body.dataset.snapshotPermissionsReady) return
    document.body.dataset.snapshotPermissionsReady = '1'
    let active
    // Persona and preset changes also update the submitted visibility.
    for (const button of document.querySelectorAll('[data-share-field]')) {
        const field = document.getElementById(button.dataset.shareField)
        const options = button.nextElementSibling.content.querySelectorAll('[data-permissions]')
        field.addEventListener('input', () => {
            const item = Array.from(options).find(option => option.dataset.permissions === field.value)
            if (item) updateBadge(button, {permissions:field.value, icon:item.querySelector('svg').outerHTML, label:item.querySelector('span').textContent})
        })
    }
    function closeMenu(restoreFocus = false) {
        if (!active) return
        const {wrapper, menu, toggle, previous, pending} = active
        active = previous
        menu.remove()
        if (previous) {
            previous.menu.inert = false
            previous.menu.querySelector('[data-share-close]').focus({preventScroll:true})
            // The save that closed this dialog must finish before we refresh its caller.
            // Returning this promise would make that same save wait on itself.
            Promise.resolve(pending).then(() => { if (active === previous) update(previous) })
            return
        }
        wrapper.classList.remove('is-open')
        toggle.setAttribute('aria-expanded', 'false')
        if (restoreFocus) toggle.focus({preventScroll: true})
    }
    function positionMenu() {
        if (!active?.menu.matches(':popover-open')) return
        const {menu, toggle} = active
        const r = toggle.getBoundingClientRect()
        if (!r.width || r.bottom < 0 || r.top > innerHeight) return closeMenu()
        if (active.previous) {
            const child = active.previous.menu.getBoundingClientRect()
            menu.style.top = Math.max(6, Math.min(child.top + 40, innerHeight - menu.offsetHeight - 6)) + 'px'
            menu.style.left = Math.max(6, Math.min(child.left + 20, innerWidth - menu.offsetWidth - 6)) + 'px'
            return
        }
        if (active.anchor || toggle.dataset.changeShare) {
            // The sidebar can be narrower than Share. Clamp the bubble to
            // the viewport but keep its caret centered on the action button.
            const edge = active.anchor ? r.right + 8 : r.left + (r.width + menu.offsetWidth) / 2
            const left = Math.max(6, Math.min(edge, innerWidth - 6) - menu.offsetWidth)
            const below = innerHeight - r.bottom - 15
            const above = r.top - 15
            const up = menu.querySelector('.abx-share-body').scrollHeight + 2 > below && above > below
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
    async function update(state, fields) {
        const {wrapper, menu, anchor} = state
        const url = wrapper.dataset.permissionsUrl
        const status = menu.querySelector('[role=status]')
        const people = menu.querySelector('[data-share-people]')
        const email = menu.querySelector('.abx-share-email')
        const csrf = document.querySelector('input[name="csrfmiddlewaretoken"]')?.value
        status.textContent = fields?.email ? 'Sending…' : ''
        try {
            const response = await fetch(url, {redirect: 'error', ...(fields && {
                method: 'POST', headers: {'X-CSRFToken': csrf}, body: new URLSearchParams(fields),
            })})
            if (!response.ok) throw new Error()
            const data = await response.json()
            if (fields?.permissions) updateBadge(wrapper, data)
            if (active !== state) return
            if (fields?.owner || (fields?.permissions && !data.url)) return closeMenu(true)
            if (data.html) {
                // Django computes effective access once, including grants inherited through the folder tree.
                people.innerHTML = data.html
                if (fields?.email) {
                    toggleEmail(menu, false)
                    status.textContent = data.invitation ? 'Invitation sent' : 'Link sent'
                }
                if (email && !email.hidden && people.querySelector('.share-add')) people.querySelector('.share-add').hidden = true
                const alone = !people.querySelector('.share-people, .share-add')
                menu.querySelector('[data-permissions="private"] small').textContent = alone ? 'Owner only' : 'Only the users below'
            }
            if (data.folder && !menu.matches(':popover-open')) {
                state.folder = data.folder
                const caption = menu.querySelector('.share-scope')
                if (caption && data.folder.is_container) caption.textContent = 'Includes child folders and snapshots stored in them. Smart folders show only matches each person can view.'
                else caption?.remove()
                menu.querySelector('.share-edit-snapshots')?.setAttribute('href', anchor?.href || data.folder.url)
            }
            if (data.crawl && !menu.matches(':popover-open')) {
                const scope = menu.querySelector('.share-scope')
                scope.textContent = 'Only signed in users can see this view'
                people.after(scope)
                menu.querySelector('.share-edit-snapshots')?.setAttribute('href', data.url)
            }
            if (fields?.permissions && data.permissions !== 'private') {
                for (const button of menu.querySelectorAll('[data-revoke]')) button.closest('label').remove()
            }
            wrapper.dataset.currentPermissions = data.permissions
            showLink(menu, data.url)
            markSelection(menu, data.permissions)
        } catch {
            if (!fields) {
                if (menu.matches(':popover-open')) return closeMenu(true)
                menu.querySelector('[role=menu]').remove()
                status.textContent = 'Could not load sharing settings.'
            } else {
                for (const select of menu.querySelectorAll('select')) select.selectedIndex = Array.from(select.options).findIndex(o => o.defaultSelected)
                status.textContent = fields.email ? 'Could not send email.' : 'Could not save sharing settings.'
            }
        } finally {
            if (active === state) positionMenu()
        }
    }
    function toggleEmail(menu, show) {
        const add = menu.querySelector('.share-add')
        const address = menu.querySelector('input[type=email]')
        add.hidden = show
        address.parentNode.hidden = !show
        address.required = show
        address.value = ''
        menu.querySelector('[role=status]').textContent = ''
        positionMenu()
        const control = show ? address : add
        control.focus()
    }
    function save(fields) {
        const state = active
        if (state.pending) return
        // Escape may dismiss a parent before its POST completes. Refresh the child only after it settles.
        const controls = state.menu.querySelectorAll('select:enabled, input:enabled, button:enabled:not([data-share-close])')
        for (const control of controls) control.disabled = true
        state.pending = update(state, fields).finally(() => {
            for (const control of controls) control.disabled = false
            state.pending = null
        })
    }
    function updateBadge(wrapper, data) {
        wrapper.dataset.currentPermissions = data.permissions
        const button = wrapper.dataset.changeShare ? wrapper : wrapper.querySelector('.snapshot-permissions-button')
        if (!button) return
        const compact = wrapper.closest('tr')?.querySelector('.snapshot-row-permission')
        button.querySelector('.snapshot-permissions-icon').innerHTML = data.icon
        if (wrapper.dataset.changeShare) {
            button.title = 'Share: ' + data.label
            const label = button.querySelector('[data-share-label]')
            if (label) {
                label.textContent = data.label
                button.setAttribute('aria-label', button.title)
            }
            return
        }
        if (compact) compact.innerHTML = data.icon
        if (compact) compact.setAttribute('aria-label', compact.title = data.label)
        button.className = 'snapshot-permissions-button snapshot-permissions-' + data.permissions
        button.title = data.label
        button.setAttribute('aria-label', button.getAttribute('aria-label').split(':')[0] + ': ' + data.label)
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
    function shareHeading({menu, wrapper, anchor, folder}) {
        // An embedded snapshot belongs to the clicked row, even on another record's change page.
        const row = wrapper.matches('.snapshot-permissions-quick') ? wrapper.closest('tr') : null
        const snapshot = row?.querySelector('.field-title_str a[title]')?.title
        const crawl = row?.querySelector('[data-crawl-name]')?.dataset.crawlName
        const mode = wrapper.dataset.changeShare || anchor?.closest('#folder-sidebar').dataset.mode || (snapshot ? 'snapshots' : crawl ? 'crawls' : 'folders')
        const draft = wrapper.hasAttribute('data-share-add')
        const entered = draft && (document.querySelector('#id_name, #id_label, #id_title')?.value.trim() ||
            document.querySelector('#id_url, #id_urls')?.value.trim().split('\n')[0])
        const name = (entered && URL.canParse(entered) ? new URL(entered).hostname : entered) || folder?.name || wrapper.dataset.shareName || anchor?.querySelector('[data-folder-label]')?.textContent || anchor?.title ||
            snapshot || crawl || wrapper.dataset.parentName || row?.querySelector('.field-name')?.textContent.trim()
        const heading = menu.querySelector('.abx-share-heading > span')
        const icon = mode === 'folders' ? '<path d="M3 7a2 2 0 0 1 2-2h5l2 2h7a2 2 0 0 1 2 2v10H3Z"/>'
            : mode === 'tags' && anchor ? '<use href="#library-tag"/>'
            : mode === 'tags' ? '<path d="M3 3h8l10 10-8 8L3 11Z"/><circle cx="7.5" cy="7.5" r="1"/>'
            : mode === 'snapshots' ? '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 9h18M7 6.5h.1m3 0h.1"/>'
            : '<circle cx="10" cy="10" r="7"/><path d="m15 15 6 6"/>'
        heading.insertAdjacentHTML('beforeend', ' <svg aria-hidden="true" viewBox="0 0 24 24">' + icon + '</svg> ')
        // Scheduled crawls and their individual runs appear in the same sidebar.
        const scope = folder?.is_smart ? 'smart_folder' : wrapper.dataset.shareScope || mode
        const type = {folders:'Folder', smart_folder:'Smart Folder', tags:'Tag', domains:'Domain', importer:'Importer',
            persona:'Persona', crawl_schedule:'Scheduled Crawl', crawl_date:'Crawl Date', crawl:'Crawl', crawls:'Crawl'}[scope]
        const title = Object.assign(document.createElement('span'), {title: name})
        if (type && (!draft || entered)) title.append(Object.assign(document.createElement('small'), {textContent: type}), ' ')
        title.append(name)
        heading.append(title)
        menu.setAttribute('aria-label', 'Share: ' + title.textContent)
    }
    async function openShare(toggle, wrapper, link, previous, focus = true) {
        const sidebar = link || previous
        const template = toggle.dataset.changeShare && document.querySelector('template[data-change-share-menu]') ||
            sidebar && document.querySelector('template[data-sidebar-share-menu]') ||
            toggle.closest('#changelist')?.querySelector('template[data-snapshot-permissions-menu]')
        if (!template) return
        const menu = template.content.firstElementChild.cloneNode(true)
        const state = active = {toggle, wrapper, menu, anchor: link, previous}
        if (previous) {
            previous.menu.inert = true
            previous.menu.after(menu)
        } else if (toggle.dataset.changeShare) {
            // Keep email and recipient controls outside the record form and
            // independent of any embedded snapshot changelist on this page.
            document.querySelector('#content').append(menu)
            toggle.setAttribute('aria-expanded', 'true')
            if (toggle.dataset.changeShare === 'snapshots') {
                menu.querySelector('.share-scope').remove()
                menu.querySelector('.share-edit-snapshots')?.remove()
            }
        } else if (link) toggle.closest('.folder-row-actions').after(menu)
        else {
            const host = toggle.matches('.snapshot-row-permission') ? toggle.closest('th, td') : wrapper
            host.append(menu)
            wrapper.classList.add('is-open')
            toggle.setAttribute('aria-expanded', 'true')
        }
        if (wrapper.hasAttribute('data-share-add')) {
            menu.querySelector('.share-scope')?.remove()
            markSelection(menu, document.getElementById(wrapper.dataset.shareField).value)
        } else if (!wrapper.dataset.permissionsUrl) {
            const href = link?.href || wrapper.dataset.shareFilter
            menu.querySelector('.abx-share-email')?.remove()
            const scope = menu.querySelector('.share-scope')
            if (wrapper.dataset.changeShare === 'persona' && wrapper.dataset.currentPermissions) {
                scope.textContent = 'Default visibility for new captures'
                menu.querySelector('[data-permissions="private"] small').textContent = 'Owner only'
                const note = scope.cloneNode()
                note.textContent = 'Only signed in users can see this view'
                menu.querySelector('[data-share-people]').after(note)
                markSelection(menu, document.getElementById(wrapper.dataset.shareField).value)
            } else {
                menu.querySelector('[role=menu]').remove()
                scope.textContent = 'Only signed in users can see this view'
            }
            menu.querySelector('.share-edit-snapshots')?.setAttribute('href', href)
            showLink(menu, href)
        } else {
            if (sidebar) menu.querySelector('[data-permissions="unlisted"]')?.remove()
            await update(state)
        }
        if (active !== state) return
        shareHeading(state)
        menu.showPopover()
        positionMenu()
        if (focus) menu.querySelector('.is-active, [data-copy-link]')?.focus({preventScroll:true})
    }
    document.addEventListener('change', event => {
        const select = event.target
        if (!active?.menu.contains(select) || !select.matches('select')) return
        const {menu} = active
        const value = select.value
        if (select.closest('.snapshot-owner')) {
            if (confirm('Transfer ownership to ' + select.selectedOptions[0].text + '?')) save({owner:value})
            else select.value = select.querySelector('[selected]').value
        } else if (value === 'email') {
            select.value = ''
            toggleEmail(menu, true)
        } else if (value) {
            const recipient = select.dataset.recipient
            const inherited = select.parentNode.querySelector('[data-permissions-url]')
            const access = !recipient ? 'read' : inherited && value === 'read' ? 'remove' : value
            save({recipient:recipient || value, access})
        }
    })
    window.addEventListener('resize', positionMenu)
    document.addEventListener('scroll', positionMenu, true)
    document.addEventListener('keydown', event => {
        if (event.target.matches('.snapshot-row-permission') && ['Enter', ' '].includes(event.key)) {
            event.preventDefault()
            event.target.click()
            return
        }
        if (!active) return
        if (event.key === 'Enter' && event.target.matches('.abx-share-email input')) {
            event.preventDefault()
            return active.menu.querySelector('[data-send-email]').click()
        }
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
        const toggle = event.target.closest('.snapshot-permissions-button, .snapshot-row-permission, [data-change-share]')
        if (toggle) {
            const same = active?.toggle === toggle
            while (active) closeMenu()
            // Compact rows already have a permission icon inside the date link.
            // Anchor to that icon without changing the size or position of the date.
            const compact = toggle.matches('.snapshot-row-permission')
            const wrapper = compact ? toggle.closest('tr')?.querySelector('.snapshot-permissions-quick') : toggle.closest('.snapshot-permissions-quick, [data-change-share]')
            if (!wrapper) return
            event.preventDefault()
            if (same) return
            return openShare(toggle, wrapper, null, null, !event.detail)
        }
        if (!active) return
        const {menu} = active
        if (!menu.contains(event.target)) return closeMenu()
        if (event.target.closest('[data-share-close]')) return closeMenu(true)
        const parent = event.target.closest('button[data-permissions-url]')
        if (parent) return openShare(active.toggle, parent, null, active)
        const revoke = event.target.closest('[data-revoke]')
        if (revoke) return save({cancel_invitation:revoke.dataset.revoke})
        if (event.target.closest('[data-cancel-email]')) return toggleEmail(menu, false)
        if (event.target.closest('[data-send-email]')) {
            const address = menu.querySelector('input[type=email]')
            if (address.reportValidity()) save({email:address.value.trim()})
            return
        }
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
        if (item && active.wrapper.dataset.shareField) {
            const field = document.getElementById(active.wrapper.dataset.shareField)
            field.value = item.dataset.permissions
            field.dispatchEvent(new Event('input', {bubbles:true}))
            field.dispatchEvent(new Event('change', {bubbles:true}))
            if (active.wrapper.hasAttribute('data-share-add')) closeMenu(true)
            else markSelection(menu, field.value)
        } else if (item) save({permissions:item.dataset.permissions})
    })
}

document.addEventListener('DOMContentLoaded', setupSnapshotPermissionsQuickEdit)
