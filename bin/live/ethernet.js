import './wisp.js';
import { spawn } from 'node:child_process';
import { BlockList } from 'node:net';
import { WebSocket, WebSocketServer } from 'ws';

const frameSize = 1514;
const maxBufferedBytes = 1024 * 1024;
const origin = process.env.ARCHIVEBOX_ORIGIN ?? 'https://live.archivebox.io';
const qemu = process.arch === 'arm64' ? 'qemu-system-aarch64' : 'qemu-system-x86_64';
const reserved = new BlockList();
for (const [address, bits] of [
	['0.0.0.0', 8], ['10.0.0.0', 8], ['100.64.0.0', 10], ['127.0.0.0', 8],
	['169.254.0.0', 16], ['172.16.0.0', 12], ['192.0.0.0', 24], ['192.0.2.0', 24],
	['192.168.0.0', 16], ['198.18.0.0', 15], ['198.51.100.0', 24], ['203.0.113.0', 24],
	['224.0.0.0', 4], ['240.0.0.0', 4],
]) {
	reserved.addSubnet(address, bits, 'ipv4');
}

function allowedFrame(frame) {
	if (frame.length < 14) return false;
	const type = frame.readUInt16BE(12);
	if (type === 0x0806) return frame.length >= 42; // ARP stays within the virtual link.
	if (type !== 0x0800 || frame.length < 34 || frame[14] >> 4 !== 4) return false;
	const destination = frame.subarray(30, 34).join('.');
	// The public demo only needs web traffic and DNS. Reject fragmented packets
	// so every allowed frame carries a transport header we can check.
	if (frame.readUInt16BE(20) & 0x3fff) return false;
	const transport = 14 + (frame[14] & 15) * 4;
	if (transport < 34 || frame.length < transport + 8) return false;
	const port = frame.readUInt16BE(transport + 2);
	if (!reserved.check(destination, 'ipv4')) {
		if (frame[23] === 6) return port === 80 || port === 443;
		if (frame[23] === 17) return port === 53 && ['1.1.1.1', '1.0.0.1'].includes(destination);
		return false;
	}

	// The guest needs the virtual gateway and DNS, but QEMU also maps the gateway to host loopback for TCP.
	if (frame[23] === 1) return destination === '10.0.2.2' || destination === '10.0.2.3';
	return frame[23] === 17 && port === 67 && (destination === '10.0.2.2' || destination === '255.255.255.255');
}

const server = new WebSocketServer({
	host: '127.0.0.1',
	port: Number(process.env.ARCHIVEBOX_ETHERNET_PORT ?? 8127),
	path: '/runtime/ethernet',
	maxPayload: frameSize,
	verifyClient: ({ origin: requestOrigin }) => requestOrigin === origin && server.clients.size < 12,
});

server.on('connection', (socket) => {
	// Reclaim disconnected browser sessions after a tunnel or device failure.
	let alive = true;
	socket.on('pong', () => { alive = true; });
	const keepalive = setInterval(() => {
		if (!alive) return socket.terminate();
		alive = false;
		socket.ping();
	}, 20_000);
	// Connect QEMU's user network to its socket backend through a hub. No guest CPU, host TAP, or elevated privileges.
	const child = spawn(qemu, [
		'-machine', 'none', '-nodefaults', '-display', 'none', '-monitor', 'none', '-serial', 'none',
		'-netdev', 'user,id=slirp,ipv6=off',
		'-netdev', 'socket,id=ethernet,fd=3',
		'-netdev', 'hubport,id=slirp-port,hubid=0,netdev=slirp',
		'-netdev', 'hubport,id=ethernet-port,hubid=0,netdev=ethernet',
	], { stdio: ['ignore', 'ignore', 'inherit', 'pipe'] });
	const link = child.stdio[3];
	let pending = Buffer.alloc(0);
	link.on('data', (chunk) => {
		// QEMU's stream sends a four-byte length before each Ethernet frame. Each WebSocket message carries one frame.
		pending = Buffer.concat([pending, chunk]);
		while (pending.length >= 4) {
			const length = pending.readUInt32BE();
			if (length < 14 || length > frameSize) {
				socket.terminate();
				return;
			}
			if (pending.length < 4 + length) break;
			if (socket.readyState === WebSocket.OPEN && socket.bufferedAmount < maxBufferedBytes) {
				socket.send(pending.subarray(4, 4 + length), { binary: true });
			}
			pending = pending.subarray(4 + length);
		}
	});
	socket.on('message', (frame, binary) => {
		if (!binary || !allowedFrame(frame) || link.destroyed || link.writableLength >= maxBufferedBytes) return;
		const packet = Buffer.allocUnsafe(4 + frame.length);
		packet.writeUInt32BE(frame.length);
		frame.copy(packet, 4);
		link.write(packet);
	});
	socket.on('close', () => {
		clearInterval(keepalive);
		child.kill();
	});
	socket.on('error', () => socket.terminate());
	link.on('error', () => socket.terminate());
	child.once('exit', () => socket.terminate());
	child.once('error', (error) => {
		console.error('Could not start QEMU user networking:', error.message);
		socket.terminate();
	});
});

for (const signal of ['SIGINT', 'SIGTERM']) {
	process.once(signal, () => {
		for (const socket of server.clients) socket.terminate();
		server.close();
	});
}
