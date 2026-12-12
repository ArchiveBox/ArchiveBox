import {createServer} from 'node:http';
import {connect} from 'node:net';
import {WebSocketServer, WebSocket} from 'ws';
import {isPublicAddress, publicLookup} from './wisp-address.mjs';

// Wisp v1 carries Android's public web traffic. The private demo server is
// routed over a MessagePort before this relay; LAN and host addresses are
// rejected after DNS resolution too, matching the existing Ethernet policy.
const lookup = publicLookup();
const packet = (type, id, bytes = []) => {
  const out = Buffer.alloc(5 + bytes.length);
  out[0] = type; out.writeUInt32LE(id, 1); out.set(bytes, 5); return out;
};
const server = createServer((request, response) => response.writeHead(404).end());
const sockets = new WebSocketServer({noServer: true, maxPayload: 65541});
server.on('upgrade', (request, socket, head) => {
  if (request.url !== '/runtime/wisp/' || request.headers.origin !== 'https://android.archivebox.io' || sockets.clients.size >= 16) return socket.destroy();
  sockets.handleUpgrade(request, socket, head, ws => sockets.emit('connection', ws));
});
sockets.on('connection', ws => {
  const streams = new Map();
  const send = (type, id, bytes) => { if (ws.readyState === WebSocket.OPEN) ws.send(packet(type, id, bytes)); };
  const close = (id, reason = 2) => { const stream = streams.get(id); if (!stream) return; streams.delete(id); stream.destroy(); send(4, id, [reason]); };
  send(3, 0, [128, 0, 0, 0]);
  ws.on('message', (data, binary) => {
    if (!binary || data.length < 5) return ws.close(1002);
    const type = data[0], id = data.readUInt32LE(1);
    if (type === 1) {
      if (data.length < 9) return ws.close(1002);
      const port = data.readUInt16LE(6), host = data.subarray(8).toString();
      if (!id || streams.has(id) || streams.size >= 32 || data[5] !== 1 || ![80, 443].includes(port) || host.length > 253) return send(4, id, [0x48]);
      // net.connect skips lookup for IP literals, so check those here too.
      if (/^[\d.]+$/.test(host) || host.includes(':')) if (!isPublicAddress(host)) return send(4, id, [0x48]);
      const stream = connect({host, port, lookup, autoSelectFamily: true});
      streams.set(id, stream);
      stream.setNoDelay(true);
      stream.setTimeout(120000, () => close(id, 0x47));
      stream.on('data', bytes => {
        if (ws.bufferedAmount > 1024 * 1024) return ws.terminate();
        send(2, id, bytes);
      });
      stream.on('error', () => close(id, 0x42));
      stream.on('end', () => close(id));
    } else if (type === 2) {
      const stream = streams.get(id);
      if (!stream) return;
      if (stream.writableLength + data.length > 1024 * 1024) return close(id, 0x49);
      stream.write(data.subarray(5), error => { if (error) close(id, 0x42); else send(3, id, [128, 0, 0, 0]); });
    } else if (type === 4) close(id);
  });
  let alive = true;
  ws.on('pong', () => { alive = true; });
  const timer = setInterval(() => { if (!alive) return ws.terminate(); alive = false; ws.ping(); }, 20000);
  ws.on('error', () => ws.terminate());
  ws.on('close', () => { clearInterval(timer); for (const stream of streams.values()) stream.destroy(); streams.clear(); });
});
server.listen(8128, '127.0.0.1');
