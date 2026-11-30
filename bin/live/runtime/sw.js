const bridgeURL = new URL('./', self.location).href;
const site = self.location.hostname === '127.0.0.1' ? 'http://127.0.0.1:8130' : 'https://archivebox.io';

self.addEventListener('install', (event) => event.waitUntil(self.skipWaiting()));
self.addEventListener('activate', (event) => event.waitUntil(self.clients.claim()));

function guestRequest(bridge, request) {
	return new Promise((resolve) => {
		const channel = new MessageChannel();
		const timeout = setTimeout(() => finish({ unavailable: true }), 125_000);
		function finish(response) {
			clearTimeout(timeout);
			channel.port1.close();
			resolve(response);
		}
		channel.port1.onmessage = ({ data }) => finish(data);
		channel.port1.onmessageerror = () => finish({ unavailable: true });
		const transfer = request.body ? [channel.port2, request.body] : [channel.port2];
		bridge.postMessage({ type: 'archivebox-request', ...request }, transfer);
	});
}

async function serveArchiveBox(event, url) {
	const { request } = event;
	const windows = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
	const bridges = windows.filter((client) => client.url === bridgeURL);
	const unavailable = (message, retry = false) => {
		const headers = new Headers({ 'Content-Type': 'text/plain; charset=utf-8', 'Cache-Control': 'no-store' });
		// The VM starts on its own. Keep an early admin navigation waiting for it.
		if (retry && request.mode === 'navigate' && request.method === 'GET') headers.set('Refresh', '5');
		return new Response(message, { status: 503, headers });
	};
	// Do not route a request to the wrong user's collection if multiple guest tabs are open.
	if (bridges.length !== 1) {
		if (request.mode === 'navigate' && url.pathname === '/') return Response.redirect(bridgeURL);
		return unavailable('Connecting to ArchiveBox…', true);
	}

	const client = await self.clients.get(event.clientId);
	const sameOrigin = [request.headers.get('Origin'), request.referrer, client?.url].some((value) => {
		if (!value) return false;
		try { return new URL(value).origin === url.origin; } catch { return false; }
	});
	const origin = request.headers.get('Origin');
	const safe = request.method === 'GET' || request.method === 'HEAD';
	// Apply the same-origin boundary before adding the VM's session cookies to a write.
	if (!safe && (!sameOrigin || (origin && origin !== url.origin))) return new Response(null, { status: 403 });

	const headers = new Headers(request.headers);
	if (!safe && !origin) headers.set('Origin', url.origin);
	if (request.referrer.startsWith(url.origin + '/')) headers.set('Referer', request.referrer);
	const result = await guestRequest(bridges[0], {
		path: url.pathname + url.search,
		method: request.method,
		headers: [...headers],
		body: safe ? undefined : await request.arrayBuffer(),
		credentials: request.credentials !== 'omit' && (sameOrigin || (safe && request.destination === 'document')),
	});
	if (result.unavailable) return unavailable('Connecting to ArchiveBox…', true);
	const outgoing = new Headers(result.headers);
	if (outgoing.get('Content-Type')?.startsWith('text/html')) {
		// Preserve ArchiveBox's CSP while allowing the official launcher to frame its own VM.
		const csp = (outgoing.get('Content-Security-Policy') ?? '').split(';')
			.map(directive => directive.trim()).filter(directive => directive && !directive.startsWith('frame-ancestors'));
		csp.push(`frame-ancestors 'self' ${site}`);
		outgoing.set('Content-Security-Policy', csp.join('; '));
		outgoing.delete('X-Frame-Options');
		outgoing.set('Cross-Origin-Embedder-Policy', 'credentialless');
	}
	return new Response(result.body, { status: result.status, statusText: result.statusText, headers: outgoing });
}

self.addEventListener('fetch', (event) => {
	const url = new URL(event.request.url);
	if (url.origin !== self.location.origin || url.pathname.startsWith('/runtime/')) return;
	// The public entry URL should still open the launcher after a previous visit
	// installed this worker. ArchiveBox uses its root inside the admin iframe.
	if (url.pathname === '/' && event.request.mode === 'navigate' && event.request.destination === 'document') return;
	event.respondWith(serveArchiveBox(event, url));
});
