// Keep credentials in this local form. Only share the saved addresses and account details with the agent.
const el = id => document.getElementById(id)
let connection
const fields = el('form').elements
const message = text => { el('message').textContent = text }

async function refresh(payload) {
    const response = await fetch('servers', payload && {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload),
    })
    const data = await response.json()
    if (!response.ok) throw new Error(data.error)
    if (payload?.discover || payload?.check) return data
    el('saved').hidden = !data.length
    el('list').replaceChildren()
    for (const account of data) {
        const row = document.createElement('div')
        row.className = 'row'
        const name = document.createElement('strong')
        const detail = document.createElement('small')
        name.textContent = account.url + (account.read_only ? ' · Read only' : '')
        detail.textContent = [account.username, ...account.addresses.filter(url => url !== account.url)].join(' · ')
        name.append(detail)
        const edit = document.createElement('button')
        edit.textContent = 'Edit'
        edit.onclick = () => {
            start()
            fields.url.value = account.addresses.join('\n')
            fields.read_only.checked = account.read_only
            fields.url.focus()
            message('')
        }
        const remove = document.createElement('button')
        remove.textContent = 'Remove'
        remove.onclick = () => {
            if (confirm('Remove ' + account.url + ' from ArchiveBox connections?')) {
                message('')
                refresh({remove: account.url}).catch(error => message(error.message))
            }
        }
        const actions = document.createElement('div')
        actions.className = 'actions'
        const check = document.createElement('button')
        check.textContent = 'Test'
        const status = document.createElement('output')
        check.onclick = async () => {
            status.textContent = 'Checking connection…'
            check.disabled = true
            try {
                const result = await refresh({check: account.url})
                status.textContent = 'Connected via ' + result.transport + ' at ' + result.url
            } catch (error) { status.textContent = error.message }
            finally { check.disabled = false }
        }
        actions.append(check, edit)
        for (const [title, path] of [['Admin','/admin/'], ['API docs','/api/v1/docs']]) {
            const link = document.createElement('a')
            link.href = new URL(path, account.url).href
            link.textContent = title
            link.target = '_blank'
            link.rel = 'noreferrer'
            actions.append(link)
        }
        actions.append(remove)
        row.append(name, actions, status)
        el('list').append(row)
    }
}
refresh().catch(error => message(error.message))
fetch('defaults').then(response => response.json()).then(defaults => {
    if (!fields.url.value) fields.url.value = defaults.addresses.join('\n')
    fields.read_only.defaultChecked = fields.read_only.disabled = defaults.read_only
}).catch(error => message(error.message))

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
            const login = url.protocol === 'https:' || ['localhost','127.0.0.1','[::1]'].includes(url.hostname)
            el('login').hidden = el('loginhelp').hidden = !login
            el('manual').open = !login
            return
        }
        const login = event.submitter === el('login') && !fields.token.value
        const token = fields.token.value.trim()
        if (!login && !token) throw new Error('Paste a superuser API key.')
        el('back').disabled = el('save').disabled = el('login').disabled = true
        if (login) message('Complete sign-in in the ArchiveBox window.')
        await refresh({...connection, ...(login ? {login} : {token}), read_only: fields.read_only.checked})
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
    fields.url.rows = Math.min(6, Math.max(urls.length, 2))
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
