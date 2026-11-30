import { fetchOver } from 'https://cdn.jsdelivr.net/npm/unkernel@0.2.0-261126-fd204d3/dist/_chunks/core.mjs';

const cookies = new Map();
const cookieName = /^archivebox_(?:sessionid|csrftoken)_[\w-]+$/;

function saveCookies(header) {
	for (const line of header.split('\r\n')) {
		if (!/^set-cookie:/i.test(line)) continue;
		const [pair, ...attributes] = line.slice('set-cookie:'.length).trim().split(';');
		const name = pair.slice(0, pair.indexOf('='));
		if (!cookieName.test(name)) continue;
		const maxAge = attributes.find((part) => /^\s*max-age=/i.test(part));
		const expires = attributes.find((part) => /^\s*expires=/i.test(part));
		const expiry = maxAge ? Date.now() + Number(maxAge.split('=')[1]) * 1000
			: expires ? Date.parse(expires.split('=')[1]) : Infinity;
		if (expiry <= Date.now()) cookies.delete(name);
		else cookies.set(name, { pair, expiry });
	}
}

function cookieHeader() {
	const values = [];
	for (const [name, { pair, expiry }] of cookies) {
		if (expiry > Date.now()) values.push(pair);
		else cookies.delete(name);
	}
	return values.join('; ');
}

export function fetchArchiveBox(vm, { path, method, headers, body, credentials }) {
	const url = new URL(`http://${self.location.host}`);
	// Set the path separately so a path beginning with // cannot replace the authority.
	const query = path.indexOf('?');
	url.pathname = query === -1 ? path : path.slice(0, query);
	if (query !== -1) url.search = path.slice(query);
	const upstream = new Headers(headers);
	// vsock is plaintext, but Django must see the visitor's HTTPS origin.
	upstream.set('X-Forwarded-Proto', self.location.protocol.slice(0, -1));
	const wireHeaders = { Cookie: credentials ? cookieHeader() : '' };
	for (const name of ['Origin', 'Referer']) {
		wireHeaders[name] = upstream.get(name);
		upstream.delete(name);
	}
	upstream.delete('Cookie');

	// The Fetch API strips Cookie and Set-Cookie. Keep them inside the worker on
	// the raw socket while Unkernel handles HTTP framing, redirects and streaming.
	const extra = new TextEncoder().encode(Object.entries(wireHeaders)
		.filter(([, value]) => value)
		.map(([name, value]) => `${name}: ${value}\r\n`).join(''));
	return fetchOver(async (_, options) => {
		const socket = await vm.connect(5797, options);
		let first = true;
		const request = new TransformStream({
			transform(chunk, controller) {
				if (first && extra.length) {
					// fetchOver writes the complete request headers in its first chunk.
					const end = chunk.indexOf(10) + 1;
					controller.enqueue(chunk.subarray(0, end));
					controller.enqueue(extra);
					chunk = chunk.subarray(end);
				}
				first = false;
				if (chunk.length) controller.enqueue(chunk);
			},
		});
		request.readable.pipeTo(socket.writable).catch(() => {});
		let header = '';
		let pending = credentials;
		const decoder = new TextDecoder('latin1');
		const readable = socket.readable.pipeThrough(new TransformStream({
			transform(chunk, controller) {
				if (pending) {
					header += decoder.decode(chunk);
					const end = header.indexOf('\r\n\r\n');
					if (end !== -1) saveCookies(header.slice(0, end));
					if (end !== -1 || header.length > 65536) {
						header = '';
						pending = false;
					}
				}
				controller.enqueue(chunk);
			},
		}));
		return { readable, writable: request.writable };
	}, url, { method, headers: upstream, body, signal: AbortSignal.timeout(120_000) });
}
