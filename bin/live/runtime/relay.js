// Reuse Vetro's framing, flow control and connection limits for the browser's
// private VM link. The only destination is this VM's ArchiveBox HTTP port.
const runtime = 'https://android.archivebox.io/live/vetro/v0.5.0-archivebox/relay/src/';

export async function connectAndroid(vm, port) {
	const [{ Lane }, { Ledger }] = await Promise.all([
		import(`${runtime}lane.mjs`), import(`${runtime}ledger.mjs`),
	]);
	let lane;
	function start() {
		lane?.end('reset', false);
		const ledger = new Ledger();
		ledger.openLane(0);
		lane = new Lane({
			ledger,
			platform: 'browser',
			destinationPolicy: (host, port) => host === '198.18.0.42' && port === 80 ? null : 'address',
			resolver: async () => { throw new Error('DNS is resolved by the Android worker'); },
			// Lifecycle messages matter too: the Android client must see `bye`
			// when a lane expires so it can reconnect instead of silently stalling.
			send: data => port.postMessage(data),
			close: () => {},
			connect() {
				const abort = new AbortController();
				const incoming = new TransformStream();
				const outgoing = new TransformStream();
				const opened = vm.connect(5797, { signal: abort.signal }).then(socket => {
					socket.readable.pipeTo(incoming.writable, { signal: abort.signal }).catch(() => {});
					outgoing.readable.pipeTo(socket.writable, { signal: abort.signal }).catch(() => {});
				});
				return { opened, readable: incoming.readable, writable: outgoing.writable, close: () => abort.abort() };
			},
		});
		lane.start();
	}
	start();
	port.onmessage = ({data}) => {
		if (data?.type === 'reset') return start();
		if (data instanceof Uint8Array || data instanceof ArrayBuffer) lane.onMessage(data).catch(console.error);
	};
}
