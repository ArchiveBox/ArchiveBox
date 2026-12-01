const loading = document.getElementById('loading');
const status = document.getElementById('status');
const elapsed = document.getElementById('elapsed');
const progress = document.getElementById('progress');
const progressLabel = document.getElementById('progress-label');
const percent = document.getElementById('percent');
const downloaded = document.getElementById('downloaded');
const speed = document.getElementById('speed');
const eta = document.getElementById('eta');
const frame = document.getElementById('admin');
const retry = document.getElementById('retry');
const launcher = new URL(location.href);
let startedAt = Date.now();
let statusAt = startedAt;
let downloadETA = 0;
let downloadProgress;
const previousStartup = Number(localStorage.getItem('archivebox-live-startup'));
// A cold start of this image took 99 seconds on the reference Chrome run.
const expectedStartup = previousStartup > 0 ? previousStartup : 99_000;
// Cold Chrome runs spent different amounts of time loading the CLI, starting
// workers, and rendering the first admin page. Estimate each step separately.
const stepSeconds = new Map([
	['Preparing the virtual machine…', 5],
	['Downloading the virtual machine…', 10],
	['Compiling the Linux kernel…', 5],
	['Starting the virtual machine…', 5],
	['Booting Linux…', 10],
	['Waiting for Linux to accept commands…', 30],
	['Opening the collection…', 8],
	['Restoring the demo collection…', 8],
	['Creating the demo collection…', 60],
	['Migrating the collection…', 60],
	['Loading ArchiveBox…', 25],
	['Starting the web server and workers…', 25],
	['Opening the admin…', 30],
	['Signing in to ArchiveBox…', 15],
]);
let attemptedLogin = false;
let showingAdmin = false;
let startup;
let ownerStartup;
const updates = new BroadcastChannel('archivebox-live');
const android = new URLSearchParams(location.search).get('android') === '1';
const androidOrigin = 'https://android.archivebox.io';
const clock = setInterval(showTiming, 1000);

function runtimeAsset(path) {
	const url = new URL(path, import.meta.url);
	// The CDN can still have the old worker after an HTML deploy.
	url.search = new URL(import.meta.url).search;
	return url;
}

function showAdmin() {
	if (showingAdmin) return;
	showingAdmin = true;
	const report = startup ? publishStartup : showStartup;
	report({ status: 'Opening the admin…', statusAt: Date.now() });
	let loginPage;
	// The admin may still be fetching assets after Django has rendered a usable document.
	const poll = setInterval(() => {
		const doc = frame.contentDocument;
		if (!doc || doc === loginPage || doc.readyState === 'loading' || doc.URL === 'about:blank') return;
		const form = doc.querySelector('form:has(input[name="username"]):has(input[name="password"])');
		if (!attemptedLogin && form) {
			attemptedLogin = true;
			loginPage = doc;
			report({ status: 'Signing in to ArchiveBox…', statusAt: Date.now() });
			form.elements.username.value = 'demo';
			form.elements.password.value = 'demo';
			// Django's own form carries the CSRF token and creates the normal session.
			form.requestSubmit();
			return;
		}
		if (startup && doc.location.pathname === '/admin/') {
			localStorage.setItem('archivebox-live-startup', String(Date.now() - startedAt));
		}
		clearInterval(poll);
		clearInterval(clock);
		frame.hidden = false;
		loading.hidden = true;
		// Opening the owner's admin finishes login before other tabs use the
		// shared session. Polling /admin/ here would render extra Django pages.
		if (startup) publishStartup({ adminOpened: true });
	}, 100);
	frame.src = '/admin/';
}

function showStartup(data) {
	// Forward initial phases and shared-owner updates as well as worker downloads.
	if (android) parent.postMessage({type:'archivebox-progress', ...data}, androidOrigin);
	if (data.error) return failed(data.error);
	if (data.startedAt) startedAt = data.startedAt;
	if (data.status && status.textContent !== data.status) {
		status.textContent = data.status;
		statusAt = data.statusAt ?? Date.now();
	}
	if (data.bytes != null) {
		downloaded.textContent = size(data.bytes);
		speed.textContent = `${size(data.speed)} / s`;
		downloadETA = data.speed > 0 ? (data.measuredAt ?? Date.now()) + (data.total - data.loaded) / data.speed * 1000 : 0;
		if (data.total) downloadProgress = data.loaded / data.total;
	}
	showTiming();
	if (!android && (startup ? data.ready : data.adminOpened)) showAdmin();
}

function showTiming() {
	const now = Date.now();
	const stepElapsed = Math.max(0, (now - statusAt) / 1000);
	elapsed.textContent = `${Math.floor(stepElapsed)} s`;

	const downloading = downloadProgress < 1;
	const stepEstimate = stepSeconds.get(status.textContent) ?? 30;
	const fraction = stepElapsed / stepEstimate;
	// After the estimate, keep advancing toward completion at a slower rate.
	// Only a real startup event advances to the next step.
	const estimate = fraction <= 1 ? 0.8 * fraction : 1 - 0.2 / fraction;
	const label = downloading ? 'Startup download' : 'Estimated step progress';
	if (progressLabel.textContent !== label) progressLabel.textContent = label;
	progress.value = downloading ? downloadProgress : estimate;
	percent.textContent = `${Math.floor(progress.value * 100)}%`;

	const remaining = Math.max(downloadETA, startedAt + expectedStartup) - now;
	eta.textContent = remaining > 0 ? `~${Math.ceil(remaining / 1000)} s` : '—';
}

function publishStartup(data) {
	startup = { ...startup, ...data };
	updates.postMessage(startup);
	showStartup(data);
}

updates.addEventListener('message', ({ data }) => {
	if (data === 'startup') {
		if (startup) updates.postMessage(startup);
	} else if (!startup) {
		ownerStartup = data;
		showStartup(data);
	}
});

async function start() {
	publishStartup({ startedAt: Date.now(), status: 'Preparing the virtual machine…', statusAt: Date.now(), adminOpened: false });
	await navigator.serviceWorker.register(runtimeAsset('./sw.js'), { scope: '/', updateViaCache: 'none' });
	await navigator.serviceWorker.ready;
	const worker = new Worker(runtimeAsset('./kernel.js'), { type: 'module', name: 'unkernel' });
	worker.addEventListener('error', event => failed(event.message));
	if (android) {
		addEventListener('message', ({source, origin, data, ports}) => {
			if (source !== parent || origin !== androidOrigin || data?.type !== 'gateway-port' || !ports[0]) return;
			worker.postMessage(data, [ports[0]]);
		});
		parent.postMessage({type:'archivebox-gateway-ready'}, androidOrigin);
	}
	navigator.serviceWorker.addEventListener('message', ({ source, data, ports }) => {
		if (source === navigator.serviceWorker.controller && data?.type === 'archivebox-request') {
			worker.postMessage(data, ports);
		}
	});
	worker.addEventListener('message', ({ data }) => {
		publishStartup(data);
	});
	document.addEventListener('visibilitychange', () => {
		if (document.hidden) worker.postMessage({ type: 'sync' });
	});
	worker.postMessage({ type: 'boot', android });
	return new Promise(() => {});
}

function size(bytes) {
	return bytes && bytes < 1024 ** 2 ? `${Math.round(bytes / 1024)} KiB` : `${(bytes / 1024 ** 2).toFixed(1)} MiB`;
}

function failed(error) {
	console.error('ArchiveBox Live', error);
	clearInterval(clock);
	status.textContent = 'ArchiveBox could not start.';
	elapsed.hidden = true;
	progressLabel.parentElement.hidden = true;
	progress.hidden = true;
	retry.hidden = false;
}

async function follow() {
	showStartup({ status: 'Waiting for ArchiveBox…', statusAt: Date.now() });
	updates.postMessage('startup');
	while (!showingAdmin) {
		await new Promise(resolve => setTimeout(resolve, 1500));
		const reopening = await navigator.locks.request('archivebox-live', { ifAvailable: true }, lock => {
			if (!lock || showingAdmin) return false;
			launcher.searchParams.delete('watch');
			location.replace(launcher);
			return true;
		});
		if (reopening) return;
		// A VM in a tab opened before this deploy cannot announce the completed login.
		// Check its shared session without following a redirect to the sign-in form.
		if (!showingAdmin && ownerStartup?.ready && ownerStartup.adminOpened == null) {
			const response = await fetch('/admin/', {
				method: 'HEAD',
				redirect: 'manual',
			}).catch(() => null);
			if (response?.ok) showAdmin();
		}
	}
}

// A single tab writes to this browser's data disk. Another tab can use its admin.
if (navigator.locks && launcher.searchParams.has('watch')) {
	follow().catch(failed);
} else if (navigator.locks) {
	navigator.locks.request('archivebox-live', { ifAvailable: true }, lock => {
		if (lock) {
			history.replaceState(null, '', './');
			return start();
		}
		// The service worker sees the document's original URL after replaceState.
		// Navigate so only the VM owner's document is selected to proxy requests.
		launcher.searchParams.set('watch', '1');
		location.replace(launcher);
	}).catch(failed);
} else start().catch(failed);
