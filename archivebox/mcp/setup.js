// Keep credentials in this local form. Only share the saved addresses and account details with the agent.
const el = id => document.getElementById(id)
let connection
const fields = el('form').elements
const message = text => { el('message').textContent = text }

async function refresh(payload) {
    const response = await fetch('servers', payload && {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload),
    }).catch(() => { throw new Error('Reopen server settings from your ArchiveBox chat.') })
    const data = await response.json()
    if (!response.ok) throw new Error(data.error)
    if (payload?.discover || payload?.check || payload?.data_dir !== undefined) return data
    el('saved').hidden = !data.length
    // Reuse untouched forms so saving a key never clears another server's pending edits.
    const list = el('list')
    const rows = new Map(Array.from(list.children, row => [row.dataset.url, row]))
    for (const [index, account] of data.entries()) {
        const row = rows.get(account.url)
        if (!row || account.url === payload?.edit || row.dataset.account !== JSON.stringify(account)) {
            const form = serverForm(account)
            if (row) row.replaceWith(form)
            else list.insertBefore(form, list.children[index] || null)
        }
        rows.delete(account.url)
    }
    for (const row of rows.values()) row.remove()
    checkServers()
}

const supportsLogin = url => url.protocol === 'https:' || ['localhost','127.0.0.1','[::1]'].includes(url.hostname)

function serverForm(account) {
    const form = el('server').content.firstElementChild.cloneNode(true)
    const {token, urls} = form.elements
    const editor = form.querySelector('.editor')
    const pencil = form.querySelector('.edit')
    const error = form.querySelector('.error')
    const get = form.querySelector('.get')
    form.dataset.url = account.url
    form.dataset.account = JSON.stringify(account)
    for (const url of account.addresses) {
        const link = document.createElement('a')
        link.href = url + '/admin/'
        link.textContent = url
        link.title = 'Open ArchiveBox admin'
        link.target = '_blank'
        link.rel = 'noreferrer'
        form.querySelector('.urls').append(link)
    }
    form.querySelector('.meta span').textContent = account.username
    urls.defaultValue = account.addresses.join('\n')
    pencil.onclick = form.querySelector('.cancel').onclick = () => {
        form.reset()
        error.textContent = ''
        editor.hidden = !editor.hidden
        pencil.setAttribute('aria-expanded', String(!editor.hidden))
        form.querySelector('.key').hidden = !editor.hidden
        if (!editor.hidden) urls.focus()
    }
    async function update(payload) {
        if (form.ariaBusy === 'true') return
        form.ariaBusy = 'true'
        token.readOnly = true
        error.textContent = payload.login ? 'Complete sign-in in the ArchiveBox window.' : 'Saving…'
        try { await refresh(payload) }
        catch (err) { error.textContent = err.message }
        finally { form.ariaBusy = 'false'; token.readOnly = false }
    }
    form.querySelector('.remove').onclick = () => {
        if (confirm('Remove ' + account.url + ' from ArchiveBox connections?')) update({remove: account.url})
    }
    get.href = account.url + '/admin/api/apitoken/'
    if (supportsLogin(new URL(account.url))) get.onclick = event => {
        event.preventDefault()
        update({edit: account.url, login: true})
    }
    token.onchange = () => {
        if (token.value.trim()) update({edit: account.url, token: token.value.trim()})
    }
    // Pasting completes the key in one action. Wait for blur or Enter for
    // typed keys so we never submit partial credentials as the user types.
    token.oninput = event => {
        if (event.inputType === 'insertFromPaste') token.onchange()
    }
    form.onsubmit = event => {
        event.preventDefault()
        if (editor.hidden) return token.onchange()
        const addresses = urls.value.trim().split(/\s+/)
        update({edit: account.url, addresses})
    }
    return form
}

function checkServers() {
    // Update only the indicator on focus. Rebuilding the forms would lose
    // the address or key the user was editing before switching windows.
    for (const form of el('list').children) {
        const status = form.querySelector('.meta output')
        if (status.dataset.state === 'checking') continue
        status.dataset.state = 'checking'
        status.textContent = 'Checking…'
        refresh({check: form.dataset.url}).then(result => {
            status.dataset.state = 'connected'
            status.textContent = 'Connected · ' + result.latency_ms + ' ms'
            status.title = result.transport + ' · ' + result.url
        }).catch(error => {
            status.dataset.state = 'error'
            status.textContent = 'Disconnected · ' + error.message
        })
    }
}
window.addEventListener('focus', checkServers)
refresh().catch(error => message(error.message))

const directory = el('directory')
const path = directory.elements.data_dir
const disconnect = directory.querySelector('.remove')
const statusText = directory.querySelector('output')
function showDirectory(value) {
    if (value === null) return
    el('local').hidden = false
    path.value = value
    disconnect.hidden = !value
}
fetch('data_dir').then(response => response.json()).then(showDirectory).catch(error => message(error.message))
async function saveDirectory(value) {
    try {
        showDirectory(await refresh({data_dir: value}))
        statusText.textContent = 'Restart the plugin to apply.'
    } catch (error) {
        statusText.textContent = error.message
    }
}
directory.onsubmit = event => {
    event.preventDefault()
    saveDirectory(path.value)
}
disconnect.onclick = () => saveDirectory('')

function start() {
    el('form').reset()
    el('address').hidden = false
    el('account').hidden = true
    el('manual').open = false
}
el('back').onclick = () => {
    const urls = fields.url.value
    start()
    fields.url.value = urls
    message('')
}
el('form').onsubmit = async event => {
    event.preventDefault()
    message('')
    try {
        const urls = fields.url.value.split(/\s+/).filter(Boolean).map(value => {
            const url = new URL(value)
            if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password || url.pathname !== '/' || url.search || url.hash) {
                throw new Error('Enter the server URL including http:// or https://.')
            }
            return url.origin
        })
        if (el('account').hidden) {
            el('next').disabled = true
            el('next').textContent = 'Checking server…'
            connection = await refresh({discover: urls})
            const url = new URL(connection.url)
            stopScanning()
            el('address').hidden = true
            el('account').hidden = false
            el('origin').textContent = url.origin
            el("getkey").href = url.origin + "/admin/api/apitoken/"
            const login = supportsLogin(url)
            el('login').hidden = el('loginhelp').hidden = !login
            el('manual').open = !login
            return
        }
        const login = event.submitter === el('login') && !fields.token.value
        const token = fields.token.value.trim()
        if (!login && !token) throw new Error('Paste a superuser API key.')
        el('back').disabled = el('save').disabled = el('login').disabled = true
        if (login) message('Complete sign-in in the ArchiveBox window.')
        await refresh({...connection, ...(login ? {login} : {token})})
        start()
        message(connection.url + ' connected.')
    } catch (error) { message(error.message) }
    finally { el('back').disabled = el('login').disabled = el('save').disabled = el('next').disabled = false; el('next').textContent = 'Continue' }
}

// One server QR can contain several network addresses for the same collection.
// Show the address before asking for credentials. Never sign in from QR data.
function decode(image, width, height) {
    const canvas = document.createElement('canvas')
    const scale = Math.min(1, 1024 / Math.max(width, height))
    canvas.width = width * scale
    canvas.height = height * scale
    const ctx = canvas.getContext('2d')
    ctx.drawImage(image, 0, 0, canvas.width, canvas.height)
    const code = window.jsQR(ctx.getImageData(0, 0, canvas.width, canvas.height).data, canvas.width, canvas.height)
    if (!code) return false
    const link = new URL(code.data)
    const urls = [...new Set(link.searchParams.getAll('server'))]
    if (link.protocol !== 'archivebox:' || link.host !== 'connect' || !urls.length ||
        [...link.searchParams.keys()].some(k => k !== 'server')) throw new Error('Scan an ArchiveBox server QR code.')
    fields.url.value = urls.join('\n')
    fields.url.rows = Math.min(6, Math.max(urls.length, 3))
    message('')
    return true
}
el('upload').onclick = () => el('file').click()
el('file').onchange = async () => {
    stopScanning()
    try {
        const image = await createImageBitmap(el('file').files[0])
        if (!decode(image, image.width, image.height)) message('Choose a clear image of the server QR code.')
        image.close()
    } catch { message('Choose an ArchiveBox server QR code.') }
    el('file').value = ''
}
const video = el('video')
let timer
function stopScanning() {
    clearInterval(timer)
    video.srcObject?.getTracks().forEach(track => track.stop())
    video.srcObject = null
    video.hidden = true
    el('scan').lastChild.textContent = 'Scan QR code'
}
window.addEventListener('pagehide', stopScanning)
el('scan').onclick = async () => {
    if (video.srcObject) return stopScanning()
    message('')
    try {
        video.srcObject = await navigator.mediaDevices.getUserMedia({video:{facingMode:'environment'}})
        video.hidden = false
        await video.play()
        el('scan').lastChild.textContent = 'Stop scanning'
        timer = setInterval(() => {
            try { if (decode(video, video.videoWidth, video.videoHeight)) stopScanning() }
            catch { stopScanning(); message('Scan an ArchiveBox server QR code.') }
        }, 250)
    } catch { stopScanning(); message('Allow camera access or open a QR image.') }
}
