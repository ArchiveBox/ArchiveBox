self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', event => event.waitUntil(self.clients.claim()));
self.addEventListener('fetch', event => {
	if (event.request.mode !== 'navigate') return;
	event.respondWith((async () => {
		const response = await fetch(event.request);
		const headers = new Headers(response.headers);
		const origin = self.location.hostname === '127.0.0.1' ? 'http://127.0.0.1:8131' : 'https://live.archivebox.io';
		headers.set('Cross-Origin-Opener-Policy', 'same-origin');
		headers.set('Cross-Origin-Embedder-Policy', 'credentialless');
		headers.set('Permissions-Policy', `cross-origin-isolated=(self "${origin}")`);
		return new Response(response.body, { status: response.status, statusText: response.statusText, headers });
	})());
});
