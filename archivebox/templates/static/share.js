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
        const state = active
        const {wrapper, menu, toggle, previous, pending} = state
        active = previous
        if (state.resolve) {
            menu.close()
            menu.remove()
            state.resolve(state.decision)
            return
        }
        menu.querySelector('.folder-menu:popover-open')?.hidePopover()
        menu.remove()
        if (previous) {
            previous.menu.inert = false
            previous.menu.querySelector('[data-share-close]').focus({preventScroll:true})
            // The save that closed this dialog must finish before we refresh its caller.
            // Returning this promise would make that same save wait on itself.
            Promise.resolve(pending).then(() => {
                if (!state.saved || active !== previous) return
                previous.saved = true
                update(previous)
            })
            return
        }
        wrapper.classList.remove('is-open')
        toggle.setAttribute('aria-expanded', 'false')
        if (restoreFocus) toggle.focus({preventScroll: true})
    }
    function positionMenu() {
        if (!active?.menu.matches(':popover-open')) return
        const {menu, toggle} = active
        if (menu.classList.contains('reviewing')) {
            menu.removeAttribute('data-placement')
            menu.style.removeProperty('--share-height')
            menu.style.left = (innerWidth - menu.offsetWidth) / 2 + 'px'
            menu.style.top = Math.max(6, (innerHeight - menu.offsetHeight) / 2) + 'px'
            return
        }
        // A bulk action popover closes when Share opens. Its trigger stays
        // on screen and remains the anchor for the permissions popover.
        const anchor = toggle.closest('.action-buttons[popover]')?.previousElementSibling || toggle
        const r = anchor.getBoundingClientRect()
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
    function showLink(menu, url, exports) {
        const link = menu.querySelector('.share-link')
        link.hidden = !url
        link.querySelector('input').value = url ? new URL(url, location.href).href : ''
        link.querySelector('[data-copy-link] span').textContent = 'Copy link'
        const button = link.querySelector('[data-share-export]')
        const formats = link.querySelector('.folder-menu')
        if (url && !button.popoverTargetElement) {
            // Sidebar menus already contain the clicked row's export filters.
            // Never substitute the current Library view for a missing scope.
            if (typeof exports === 'string') formats.innerHTML = exports
            else if (exports) formats.append(exports.cloneNode(true))
            if (formats.querySelector('[data-export-format]')) {
                button.popoverTargetElement = formats
                const assets = link.querySelector('[data-export-assets]')
                const ready = async () => {
                    // The Library already loads this module. Reuse it across
                    // Share templates and wait for its download handlers on forms.
                    await import(assets.dataset.exportAssets)
                    window.FolderSidebar.initializeMenu(formats, () => button)
                    button.hidden = false
                }
                if (window.FolderSidebar) ready()
                else {
                    const dependencies = assets.content.cloneNode(true)
                    dependencies.querySelector('script').addEventListener('load', ready)
                    document.head.append(dependencies)
                }
            }
        }
        positionMenu()
    }
    async function update(state, fields) {
        const {wrapper, menu, anchor} = state
        const url = state.bulk ? location.href : wrapper.dataset.permissionsUrl
        const status = menu.querySelector('[role=status]')
        const people = menu.querySelector('[data-share-people]')
        const email = menu.querySelector('.abx-share-email')
        const csrf = document.querySelector('input[name="csrfmiddlewaretoken"]')?.value
        status.textContent = fields ? 'Saving…' : ''
        try {
            const response = await fetch(url, {redirect: 'error', ...(fields && {
                method: 'POST', headers: {'X-CSRFToken': csrf}, body: new URLSearchParams(fields),
            })})
            if (!response.ok && wrapper.hasAttribute('data-share-transfer')) {
                status.textContent = response.status === 400 ? await response.text() : 'Could not transfer ownership.'
                return
            }
            const data = await response.json()
            if (!response.ok) {
                status.textContent = data.error || 'Could not save sharing settings.'
                return
            }
            status.textContent = ''
            if (data.redirect) return location.assign(data.redirect)
            // A transfer returns just the owner id, with no visibility badge.
            if (fields && !data.review) state.saved = true
            if (fields && data.icon) updateBadge(wrapper, data)
            if (active !== state) return
            if (data.review) return review(menu, data)
            if (data.owner && fields?.has('owner')) return closeMenu(true)
            const edits = !fields && menu.matches(':popover-open') && changes(state)
            review(menu)
            menu.querySelector('.abx-share-save').hidden = true
            if (fields?.has('permissions') && !data.url && !data.sent) return closeMenu(true)
            if (data.html) {
                // Django computes effective access once, including grants inherited through the folder tree.
                people.innerHTML = data.html
                if (data.sent) {
                    toggleEmail(menu, false)
                    status.textContent = data.invitation ? 'Invitation sent' : 'Link sent'
                }
                if (email && !email.hidden && people.querySelector('.share-add')) people.querySelector('.share-add').hidden = true
                const alone = !people.querySelector('.share-people label, .share-add')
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
            wrapper.dataset.currentPermissions = data.permissions
            showLink(menu, data.url, data.exports)
            markSelection(menu, edits && edits.get('permissions') || data.permissions)
            if (edits?.size) restoreDraft(menu, edits)
        } catch {
            if (!fields) {
                if (menu.matches(':popover-open')) return closeMenu(true)
                menu.querySelector('[role=menu]').remove()
                status.textContent = 'Could not load sharing settings.'
            } else {
                status.textContent = fields.has('email') ? 'Could not send email.' : 'Could not save sharing settings.'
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
    // Build icons only for domains the user has actually opened. A large
    // selection can otherwise create thousands of hidden images on Save.
    function showDomains(list, expanded = false) {
        const data = list.querySelector('script')
        const domains = JSON.parse(data.textContent)
        const shown = list.querySelectorAll('span')
        if (!expanded) for (const item of [...shown].slice(4)) item.remove()
        for (const [host, icon] of domains.slice(shown.length, expanded ? undefined : 4)) {
            const item = document.createElement('span')
            if (icon) item.append(Object.assign(new Image(15, 15), {alt:'', loading:'lazy', src:icon}))
            item.append(host)
            data.before(item)
        }
    }
    function showProfiles(menu, direction = 0) {
        const pager = menu.querySelector('.share-pages')
        const profiles = [...menu.querySelectorAll('.share-persona')]
        if (!profiles.length) return
        const size = innerWidth <= 540 || innerHeight < 800 ? 3 : 4
        // Keep the first visible persona on screen across rotation or a resize.
        if (!direction && Number(pager?.dataset.size) === size) return
        const current = profiles.findIndex(p => !p.hidden)
        const start = (Math.floor(current / size) + direction) * size
        profiles.forEach((p, i) => {
            p.hidden = i < start || i >= start + size
            if (!p.hidden && !p.querySelector('.share-domains span')) showDomains(p.querySelector('.share-domains'))
        })
        if (!pager) return
        pager.dataset.size = size
        pager.hidden = profiles.length <= size
        const end = Math.min(start + size, profiles.length)
        pager.firstElementChild.textContent = (start + 1) + (start + 1 === end ? '' : '–' + end) + ' of ' + profiles.length + ' personas'
        pager.querySelector('[data-page="-1"]').disabled = !start
        pager.querySelector('[data-page="1"]').disabled = start + size >= profiles.length
        menu.querySelector('.share-profiles').scrollTop = 0
    }
    function createMenu(template) {
        const menu = template.content.firstElementChild.cloneNode(true)
        menu.addEventListener('error', event => {
            if (event.target.matches('.share-domains img')) event.target.hidden = true
        }, true)
        return menu
    }
    // A modal draft needs a second top-layer dialog so the draft stays inert.
    // The review, paging, consent and decision are identical to the inline sheet.
    window.reviewCaptureShare = data => new Promise(resolve => {
        while (active) closeMenu()
        const menu = createMenu(document.querySelector('template[data-share-dialog]'))
        menu.addEventListener('cancel', event => {
            event.preventDefault()
            closeMenu()
        })
        document.querySelector('#content').append(menu)
        active = {menu, resolve}
        menu.showModal()
        review(menu, data)
    })
    function review(menu, {review: html = '', confirmation} = {}) {
        active.confirmation = confirmation
        const panel = menu.querySelector('[data-share-review]')
        panel.innerHTML = html
        panel.hidden = !html
        const edit = menu.querySelector('[data-share-edit]')
        if (edit) edit.hidden = !!html
        menu.classList.toggle('reviewing', !!html)
        menu.querySelector('.abx-share-body').scrollTop = 0
        if (html) {
            showProfiles(menu)
            panel.querySelector('[data-share-back]').focus({preventScroll:true})
        }
        positionMenu()
    }
    function changes({menu, wrapper, bulk}) {
        const fields = new URLSearchParams()
        const visibility = menu.querySelector('[aria-checked=true]')?.dataset.permissions
        if (visibility && (bulk || visibility !== wrapper.dataset.currentPermissions)) fields.set('permissions', visibility)
        const owner = menu.querySelector('.snapshot-owner select')
        if (owner && !owner.selectedOptions[0].defaultSelected) fields.set('owner', owner.value)
        for (const select of menu.querySelectorAll('[data-recipient]')) {
            if (select.selectedOptions[0].defaultSelected) continue
            const inherited = select.parentNode.querySelector('[data-permissions-url]')
            fields.set('access_' + select.dataset.recipient, inherited && select.value === 'read' ? 'remove' : select.value)
        }
        for (const button of menu.querySelectorAll('label[hidden] [data-revoke]')) fields.append('cancel_invitation', button.dataset.revoke)
        return fields
    }
    function draft(menu) {
        const changed = changes(active).size > 0
        menu.querySelector('.abx-share-save').hidden = !changed
        menu.querySelector('[role=status]').textContent = ''
        // A link for the old audience must not be copied before Save.
        const link = menu.querySelector('.share-link')
        link.hidden = changed || !link.querySelector('input').value
        positionMenu()
    }
    function restoreDraft(menu, edits) {
        // A parent save can add or remove inherited rows. Snapshot only the
        // child's unsaved choices that are still available under the new grants.
        function select(control, value) {
            if (!control?.querySelector('option[value="' + value + '"]')) return
            control.value = value
            control.dispatchEvent(new Event('change', {bubbles:true}))
        }
        for (const [key, value] of edits) {
            if (key === 'cancel_invitation') menu.querySelector('[data-revoke="' + value + '"]')?.click()
            if (!key.startsWith('access_')) continue
            const id = key.slice(7)
            const row = '[data-recipient="' + id + '"]'
            if (!menu.querySelector(row) && value !== 'remove') select(menu.querySelector('.share-add'), id)
            select(menu.querySelector(row), value)
        }
        if (edits.has('owner')) select(menu.querySelector('.snapshot-owner select'), edits.get('owner'))
        draft(menu)
    }
    function save(action = 'save') {
        const state = active
        if (state.pending) return
        const decision = {share_action: action}
        if (action !== 'save') decision.confirmation = state.confirmation
        if (state.resolve) {
            state.decision = decision
            return closeMenu()
        }
        const {menu, bulk} = state
        const fields = new URLSearchParams(bulk)
        for (const [key, value] of changes(state)) fields.append(key, value)
        for (const [key, value] of Object.entries(decision)) fields.set(key, value)
        const email = menu.querySelector('input[type=email]')
        if (email?.required) {
            if (!email.reportValidity()) return
            fields.set('email', email.value.trim())
        }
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
    document.addEventListener('submit', event => {
        if (!event.target.matches('[data-share-transfer]')) return
        event.preventDefault()
        while (active) closeMenu()
        openShare(event.target.querySelector('[type=submit]'), event.target)
    })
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
        const transfer = wrapper.hasAttribute('data-share-transfer')
        const template = transfer && document.querySelector('template[data-snapshot-permissions-menu]') ||
            toggle.dataset.changeShare && document.querySelector('template[data-change-share-menu]') ||
            sidebar && document.querySelector('template[data-sidebar-share-menu]') ||
            toggle.closest('#changelist')?.querySelector('template[data-snapshot-permissions-menu]')
        if (!template) return
        const menu = createMenu(template)
        const state = active = {toggle, wrapper, menu, anchor: link, previous}
        if (transfer) {
            document.querySelector('#content').append(menu)
            state.bulk = new URLSearchParams(new FormData(wrapper))
            menu.querySelector('[data-share-edit]').hidden = true
            menu.showPopover()
            return save()
        }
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
            const host = toggle.dataset.shareBulk ? document.getElementById('content') : toggle.matches('.snapshot-row-permission') ? toggle.closest('th, td') : wrapper
            host.append(menu)
            wrapper.classList.add('is-open')
            toggle.setAttribute('aria-expanded', 'true')
        }
        if (toggle.dataset.shareBulk) {
            // Capture the same selection (including select-across) for review and confirmation.
            state.bulk = new URLSearchParams(new FormData(toggle.form))
            state.bulk.set('action', toggle.dataset.shareBulk)
            state.bulk.set('index', '0')
            menu.querySelector('.share-scope')?.remove()
            menu.querySelector('[data-permissions="private"] small').textContent = 'Only users with access'
        } else if (wrapper.hasAttribute('data-share-add')) {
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
            showLink(menu, href, wrapper.closest('.folder-menu')?.querySelector('.snapshot-export-links'))
        } else {
            if (sidebar) menu.querySelector('[data-permissions="unlisted"]')?.remove()
            await update(state)
        }
        if (active !== state) return
        if (state.bulk) {
            const label = toggle.dataset.shareBulk === 'set_crawl_permissions' ? 'Selected crawls' : 'Selected snapshots'
            menu.querySelector('.abx-share-heading > span').append(' ' + label)
            menu.setAttribute('aria-label', 'Share: ' + label)
        } else shareHeading(state)
        menu.showPopover()
        positionMenu()
        if (focus) menu.querySelector('.is-active, [data-copy-link]')?.focus({preventScroll:true})
    }
    document.addEventListener('change', event => {
        const select = event.target
        if (!active?.menu.contains(select)) return
        if (select.matches('[data-share-consent]')) active.menu.querySelector('[data-share-confirm]').disabled = !select.checked
        if (!select.matches('select')) return
        const {menu} = active
        const value = select.value
        if (select.matches('.share-add')) {
            const option = select.selectedOptions[0]
            select.value = ''
            if (value === 'email') return toggleEmail(menu, true)
            if (!value) return
            const label = menu.querySelector('[data-new-recipient]').content.firstElementChild.cloneNode(true)
            label.querySelector('span').title = option.text
            label.querySelector('span').append(option.text)
            const role = label.querySelector('select')
            role.dataset.recipient = value
            role.setAttribute('aria-label', 'Access for ' + option.text)
            if (option.dataset.staff !== '1') role.querySelector('[value=write]').remove()
            option.hidden = true
            menu.querySelector('.share-people').append(label)
            role.focus()
        } else if (value === 'remove' && !select.querySelector('[selected]')) {
            menu.querySelector('.share-add [value="' + select.dataset.recipient + '"]').hidden = false
            select.closest('label').remove()
        } else if (select.matches('.snapshot-owner select')) {
            // Ownership transfer invalidates outstanding invitations.
            const transferred = !select.selectedOptions[0].defaultSelected
            const add = menu.querySelector('.share-add [value=email]')
            for (const option of menu.querySelectorAll('.share-add option')) option.disabled = option === add ? transferred : option.value === value
            if (menu.querySelector('input[type=email]')?.required) toggleEmail(menu, false)
            for (const role of menu.querySelectorAll('[data-recipient]')) role.closest('label').hidden = role.dataset.recipient === value
        }
        draft(menu)
    })
    window.addEventListener('resize', () => {
        if (active) showProfiles(active.menu)
        positionMenu()
    })
    document.addEventListener('scroll', event => {
        if (active && !active.menu.contains(event.target)) positionMenu()
    }, true)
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
        if (event.key === 'Escape' && !active.menu.querySelector('select:open, .folder-menu:popover-open')) {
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
        const bulk = event.target.closest('[data-share-bulk]')
        if (bulk) {
            const same = active?.toggle === bulk
            while (active) closeMenu()
            bulk.closest('.action-buttons:popover-open')?.hidePopover()
            if (!same) openShare(bulk, bulk)
            return
        }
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
        if (revoke) {
            revoke.closest('label').hidden = true
            return draft(menu)
        }
        if (event.target.closest('[data-share-back]')) {
            if (active.resolve || active.wrapper.hasAttribute('data-share-transfer')) return closeMenu(true)
            review(menu)
            // The Back button was removed. Keep keyboard navigation inside the draft.
            return menu.querySelector('input[type=email]:required, [data-share-save]').focus()
        }
        if (event.target.closest('[data-share-confirm]') && menu.querySelector('[data-share-consent]').checked) {
            return save('confirmed')
        }
        if (event.target.closest('[data-anonymize]')) return save('anonymize')
        if (event.target.closest('[data-share-save], [data-send-email]')) return save()
        const more = event.target.closest('[data-more-domains]')
        if (more) {
            const expanded = more.getAttribute('aria-expanded') !== 'true'
            showDomains(more.parentNode, expanded)
            more.setAttribute('aria-expanded', expanded)
            if (expanded) more.dataset.label = more.textContent
            more.textContent = expanded ? 'Show less' : more.dataset.label
            return positionMenu()
        }
        const page = event.target.closest('[data-page]')
        if (page) {
            showProfiles(menu, Number(page.dataset.page))
            return positionMenu()
        }
        if (event.target.closest('[data-cancel-email]')) return toggleEmail(menu, false)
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
        } else if (item) {
            markSelection(menu, item.dataset.permissions)
            draft(menu)
        }
    })
}

document.addEventListener('DOMContentLoaded', setupSnapshotPermissionsQuickEdit)
