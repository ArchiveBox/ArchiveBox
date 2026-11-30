const runtime = new URL('https://live.archivebox.io/runtime/');
if (location.hostname === '127.0.0.1') {
	runtime.host = '127.0.0.1:8131';
	runtime.protocol = 'http:';
}
const open = document.getElementById('open');
open.href = runtime.href;

try {
	if (!crossOriginIsolated) {
		// Pages serves the initial document. One service worker navigation adds isolation for the VM's CPU threads.
		await navigator.serviceWorker.register('./isolation.js');
		await navigator.serviceWorker.ready;
		if (!sessionStorage.getItem('archivebox-live-isolation')) {
			sessionStorage.setItem('archivebox-live-isolation', '1');
			location.reload();
		} else throw new Error('Cross-origin isolation is unavailable');
	} else {
		sessionStorage.removeItem('archivebox-live-isolation');
		const frame = document.createElement('iframe');
		frame.title = 'ArchiveBox Live';
		frame.allow = `cross-origin-isolated ${runtime.origin}; fullscreen`;
		frame.src = runtime.href;
		document.body.append(frame);
	}
} catch (error) {
	console.error('Could not open ArchiveBox Live', error);
	document.getElementById('status').textContent = 'Open ArchiveBox Live in a new page.';
	document.querySelector('progress').hidden = true;
	open.hidden = false;
}
