// Keep credentials in this local form. The agent only receives server names and URLs.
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
    if (payload?.discover) return data
    el('saved').hidden = !data.length
    el('list').replaceChildren()
    for (const account of data) {
        const row = document.createElement('div')
        row.className = 'row'
        const name = document.createElement('strong')
        const detail = document.createElement('small')
        name.textContent = account.name
        detail.textContent = account.username + ' · ' + account.addresses.join(' · ')
        name.append(detail)
        const edit = document.createElement('button')
        edit.textContent = 'Edit'
        edit.onclick = () => {
            start()
            fields.url.value = account.addresses.join('\n')
            fields.name.value = account.name
            fields.url.focus()
            message('')
        }
        const remove = document.createElement('button')
        remove.textContent = 'Remove'
        remove.onclick = () => {
            if (confirm('Remove ' + account.name + ' from ArchiveBox connections?')) {
                message('')
                refresh({remove: account.name}).catch(error => message(error.message))
            }
        }
        const actions = document.createElement('div')
        actions.className = 'actions'
        actions.append(edit, remove)
        row.append(name, actions)
        el('list').append(row)
    }
}
refresh().catch(error => message(error.message))

function signIn(login) {
    el('login').ariaPressed = String(login)
    el('key').ariaPressed = String(!login)
    el('credentials').hidden = !login
    el('token').hidden = login
    fields.username.required = fields.password.required = login
    fields.token.required = !login
    el('save').textContent = login ? 'Sign in & save' : 'Save server'
}
el('login').onclick = () => signIn(true)
el('key').onclick = () => signIn(false)
function start() {
    el('form').reset()
    el('address').hidden = false
    el('account').hidden = true
    for (const field of ['username','password','token','name']) fields[field].required = false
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
            fields.name.value ||= url.host.replaceAll(':', '-').replace(/[[\]]/g, '')
            fields.name.required = true
            el('login').disabled = url.protocol !== 'https:' && !['localhost','127.0.0.1','[::1]'].includes(url.hostname)
            signIn(!el('login').disabled)
            fields.name.select()
            return
        }
        el('save').disabled = true
        const name = fields.name.value.trim()
        const auth = el('credentials').hidden ? {token: fields.token.value.trim()} : {username: fields.username.value, password: fields.password.value}
        await refresh({name, ...connection, ...auth})
        start()
        message(name + ' connected.')
    } catch (error) { message(error.message) }
    finally { el('save').disabled = el('next').disabled = false; el('next').textContent = 'Continue' }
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
