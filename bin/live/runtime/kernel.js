import { BaseDisk, bundledKernelUrl, createKernel, HttpBase } from 'https://cdn.jsdelivr.net/npm/unkernel@0.3.0-261202-b033dc7/dist/web.mjs';
import { fetchArchiveBox } from './http.js';

let vm;
let ready = false;
let androidPort;
let android = false;
let completed = 0;
const steps = 5;
async function attachAndroid() {
  if (!ready || !androidPort || !android) return;
  const { connectAndroid } = await import('./relay.js?v=3');
  await connectAndroid(vm, androidPort);
  postMessage({androidReady:true});
}

function reportStatus(status) {
	postMessage({ status, statusAt: Date.now(), completed, steps });
}

async function ethernet() {
	const url = new URL('./ethernet', self.location);
	url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
	const socket = new WebSocket(url);
	socket.binaryType = 'arraybuffer';
	await new Promise((resolve, reject) => {
		const timeout = AbortSignal.timeout(5000);
		timeout.addEventListener('abort', () => reject(timeout.reason), { once: true });
		socket.addEventListener('open', resolve, { once: true });
		socket.addEventListener('error', () => reject(new Error('Could not connect the guest network')), { once: true });
	});
	let kernel;
	socket.addEventListener('message', ({ data }) => kernel?.receiveFrame(new Uint8Array(data)));
	return {
		mac: new Uint8Array([0x52, 0x54, 0x00, 0x12, 0x34, 0x56]),
		attach(deviceKernel) { kernel = deviceKernel; },
		send(frame) {
			if (socket.readyState === WebSocket.OPEN && socket.bufferedAmount < 1024 * 1024) socket.send(frame);
		},
		close() { socket.close(); },
	};
}

async function getBytes(path, options) {
	const response = await fetch(path, options);
	if (!response.ok) throw new Error(`${path}: HTTP ${response.status}`);
	return new Uint8Array(await response.arrayBuffer());
}

function runtimeAsset(path) {
	const url = new URL(path, self.location);
	// Keep the setup script and prefetch ranges aligned with the versioned worker.
	url.search = self.location.search;
	return url;
}

async function prefetchStartup(distro, ranges) {
	let next = 0;
	// Share HttpBase's pending ranges and cached blocks with the guest's own reads.
	await Promise.all(Array.from({ length: 4 }, async () => {
		while (!ready && next < ranges.length) {
			const [start, end] = ranges[next++];
			await distro.read(start, end - start);
		}
	}));
}

async function openGuestImage() {
	const plan = JSON.parse(new TextDecoder().decode(await getBytes(runtimeAsset('./startup-ranges.json'), { cache: 'no-cache' })));
	// Each image stays at an immutable URL while an open guest reads it.
	const artifacts = new URL(`./artifacts/${plan.version}/`, self.location);
	const [image, index] = await Promise.all([
		HttpBase.open(new URL('archivebox.erofs', artifacts).href, { strict: true }),
		getBytes(new URL('archivebox-index.sqlite3.gz', artifacts)),
	]);
	return { plan, image, index };
}

async function boot() {
	let slot = performance.now();
	let bytes = 0;
	let distro;
	let kernelBytes = 0;
	const startupChunks = new Map();
	let startupBytes = 0;
	function report() {
		const now = performance.now();
		const current = kernelBytes + (distro?.stats.bytes ?? 0);
		const speed = (current - bytes) * 1000 / (now - slot);
		// Only completed blocks from this image's startup plan advance the bar.
		// Opportunistic reads outside the plan still count as downloaded bytes.
		let loaded = 0;
		for (const [chunk, size] of startupChunks) if (distro.chunks.has(chunk)) loaded += size;
		postMessage({ bytes: current, speed, loaded, total: startupBytes, measuredAt: Date.now(), completed, steps });
		slot = now;
		bytes = current;
	}
	const timer = setInterval(report, 400);
	try {
		reportStatus('Downloading the virtual machine…');
		// The WASM download and network handshake do not depend on the guest disk.
		// Pass the response to Unkernel so its SMP selection and byte reporting still apply.
		const [kernel, net, setup, { plan, image, index }] = await Promise.all([
			fetch(bundledKernelUrl).then(response => {
				if (!response.ok) throw new Error(`${bundledKernelUrl}: HTTP ${response.status}`);
				return response;
			}),
			ethernet(),
			getBytes(runtimeAsset('./setup.sh')),
			openGuestImage(),
		]);
		distro = image;
		if (plan.imageSize !== distro.size) throw new Error('The ArchiveBox image does not match its startup ranges');
		for (const [start, end] of plan.ranges) {
			for (let offset = start; offset < end; offset += distro.chunkSize) {
				startupChunks.set(offset / distro.chunkSize, Math.min(distro.chunkSize, end - offset));
			}
		}
		startupBytes = [...startupChunks.values()].reduce((total, size) => total + size, 0);
		prefetchStartup(distro, plan.ranges).catch(console.warn);
		report();
		vm = await createKernel({
			kernel,
			memoryMiB: 2048,
			// Shared memory keeps capture workers and Chromium on separate guest CPUs.
			cpus: self.crossOriginIsolated ? Math.min(4, navigator.hardwareConcurrency) : 1,
			distro: new BaseDisk(distro),
			disks: [{ kind: 'data', template: 'bundled', size: 8 * 1024 ** 3 }],
			mounts: { '/mnt/archivebox': { 'setup.sh': setup, 'index.sqlite3.gz': index } },
			net,
			onProgress(event) {
				if (event.stage === 'download' && event.what === 'kernel') kernelBytes = event.loaded;
				if (event.stage === 'compile') reportStatus('Compiling the Linux kernel…');
				if (event.stage === 'instantiate') reportStatus('Starting the virtual machine…');
				if (event.stage === 'start') reportStatus('Booting Linux…');
			},
		});
		// exec waits for the guest to accept commands, including time spent booting Linux.
		completed = 1;
		reportStatus('Waiting for Linux to accept commands…');
		const configureNetwork = await vm.exec('/bin/sh', ['-ec', `
			ethtool -K eth0 tso off sg off tx off
			printf 'nameserver 1.1.1.1\nnameserver 1.0.0.1\n' > /etc/resolv.conf
		`], { user: 'root' });
		if (configureNetwork.exitCode !== 0) throw new Error(configureNetwork.stderr);
		completed = 2;
		reportStatus('Opening the collection…');
		const process = await vm.spawn('/bin/bash', ['/mnt/archivebox/setup.sh', android ? 'http://live.archivebox.io' : self.location.origin], { user: 'root' });
		const decoder = new TextDecoder();
		let pending = '';
		process.output.pipeTo(new WritableStream({ write(data) {
			const output = decoder.decode(data, { stream: true });
			console.debug(output);
			if (ready) return;
			// PTY chunks can split a line or a UTF-8 character. Keep only startup milestones in the UI.
			const lines = (pending + output).split(/[\r\n]+/);
			pending = lines.pop().slice(-4096);
			for (const line of lines) {
				if (line.startsWith('ARCHIVEBOX_STARTUP ')) reportStatus(line.slice('ARCHIVEBOX_STARTUP '.length));
				if (line.includes('Starting ArchiveBox webserver')) reportStatus('Starting the web server and workers…');
			}
		} })).catch(console.error);
		await Promise.race([waitForAdmin(), process.ended.then(() => { throw new Error('The ArchiveBox server exited'); })]);
		completed = 3;
		if (android) {
			reportStatus('Signing in to ArchiveBox…');
			// Validate the persisted token through the running server. Starting a second
			// Django process on every visit repeats imports and configuration loading.
			const response = await fetchArchiveBox(vm, {
				path: '/api/v1/auth/check_api_token', method: 'POST',
				headers: [['Content-Type', 'application/json']], credentials: false,
				body: new TextEncoder().encode(JSON.stringify({token:'3c15c64f0ad0416bbd7d64f9e7ebd990'})).buffer,
			});
			if (!response.ok) throw new Error(`Demo sign-in: HTTP ${response.status}`);
			const authentication = await response.json();
			if (!authentication.success || authentication.username !== 'demo') {
				// This public demo token exists only in the visitor's private browser VM.
				// Use the normal ORM so API authentication and permissions stay intact.
				const result = await vm.exec('/bin/bash', ['-ec', `source /opt/archivebox/env.sh
cd /home/user/archivebox
archivebox shell -c "from django.contrib.auth import get_user_model; from archivebox.api.models import APIToken; APIToken.objects.get_or_create(token='3c15c64f0ad0416bbd7d64f9e7ebd990', defaults={'created_by':get_user_model().objects.get(username='demo'), 'expires':None})"`], {user:'user'});
				if (result.exitCode !== 0) throw new Error(result.stderr);
			}
		}
		completed = 4;
		reportStatus('Connecting to ArchiveBox…');
		ready = true;
		await attachAndroid();
		completed = 5;
		reportStatus('Ready');
		postMessage({ ready, completed, steps });
	} finally {
		clearInterval(timer);
	}
}

async function waitForAdmin() {
	const signal = AbortSignal.timeout(240_000);
	while (!signal.aborted) {
		try {
			const socket = await vm.connect(5797, { signal });
			await Promise.allSettled([socket.readable.cancel(), socket.writable.close()]);
			return;
		} catch {
			await new Promise(resolve => setTimeout(resolve, 750));
		}
	}
	throw signal.reason;
}

self.addEventListener('message', async ({ data, ports: [port] }) => {
	if (data.type === 'boot') { android = data.android === true; boot().catch(error => postMessage({ error: String(error) })); }
	if (data.type === 'gateway-port' && port && android) { androidPort = port; attachAndroid().catch(error => postMessage({error:String(error)})); return; }
	if (data.type === 'sync') vm?.sync().catch(console.error);
	if (data.type !== 'archivebox-request' || !port) return;
	try {
		if (!ready) throw new Error('ArchiveBox is starting');
		const response = await fetchArchiveBox(vm, data);
		response.headers.delete('Set-Cookie');
		port.postMessage({
			body: response.body,
			status: response.status,
			statusText: response.statusText,
			headers: [...response.headers],
		}, response.body ? [response.body] : []);
	} catch {
		port.postMessage({ unavailable: true });
	} finally {
		port.close();
	}
});
