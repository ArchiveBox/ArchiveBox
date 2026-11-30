import { BaseDisk, createKernel, HttpBase } from 'https://cdn.jsdelivr.net/npm/unkernel@0.2.0-261126-fd204d3/dist/web.mjs';
import { fetchArchiveBox } from './http.js';

let vm;
let ready = false;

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

async function getBytes(path) {
	const response = await fetch(path);
	if (!response.ok) throw new Error(`${path}: HTTP ${response.status}`);
	return new Uint8Array(await response.arrayBuffer());
}

async function boot() {
	let slot = 0;
	let bytes = 0;
	let distro;
	let download = { loaded: 0, total: 0 };
	// The filesystem is read in ranges. Report bytes the guest actually received,
	// and keep the kernel's known download size separate from demand-paged data.
	function report() {
		const now = performance.now();
		const current = download.loaded + (distro?.stats.bytes ?? 0);
		const speed = slot ? (current - bytes) * 1000 / (now - slot) : 0;
		postMessage({ bytes: current, speed, loaded: download.loaded, total: download.total });
		slot = now;
		bytes = current;
	}
	const timer = setInterval(report, 750);
	try {
		postMessage({ status: 'Downloading the virtual machine…' });
		const net = ethernet();
		net.catch(() => {});
		const mounts = Promise.all([getBytes('./setup.sh'), getBytes('./artifacts/archivebox-index.sqlite3.gz')]);
		mounts.catch(() => {});
		distro = await HttpBase.open(new URL('./artifacts/archivebox.erofs', self.location).href, { strict: true });
		const [setup, index] = await mounts;
		vm = await createKernel({
			memoryMiB: 2048,
			// Shared memory keeps capture workers and Chromium on separate guest CPUs.
			cpus: self.crossOriginIsolated ? Math.min(4, navigator.hardwareConcurrency) : 1,
			distro: new BaseDisk(distro),
			disks: [{ kind: 'data', template: 'bundled', size: 8 * 1024 ** 3 }],
			mounts: { '/mnt/archivebox': { 'setup.sh': setup, 'index.sqlite3.gz': index } },
			net: await net,
			onProgress(event) {
				if (event.stage === 'download' && event.what === 'kernel') download = event;
				if (event.stage === 'start') postMessage({ status: 'Booting Linux…' });
			},
		});
		const configureNetwork = await vm.exec('/bin/sh', ['-ec', `
			ethtool -K eth0 tso off sg off tx off
			printf 'nameserver 1.1.1.1\nnameserver 1.0.0.1\n' > /etc/resolv.conf
		`], { user: 'root' });
		if (configureNetwork.exitCode !== 0) throw new Error(configureNetwork.stderr);
		postMessage({ status: 'Starting ArchiveBox…' });
		const process = await vm.spawn('/bin/bash', ['/mnt/archivebox/setup.sh', self.location.origin], { user: 'root' });
		process.output.pipeTo(new WritableStream({ write: data => console.debug(new TextDecoder().decode(data)) })).catch(console.error);
		await Promise.race([waitForAdmin(), process.ended.then(() => { throw new Error('The ArchiveBox server exited'); })]);
		ready = true;
		postMessage({ ready });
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
	if (data.type === 'boot') boot().catch(error => postMessage({ error: String(error) }));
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
