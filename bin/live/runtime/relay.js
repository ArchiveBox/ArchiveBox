// The Android worker reaches only this visitor's ArchiveBox HTTP socket.
// Raw streams preserve cookies, redirects, cache headers and POST bodies;
// no request or demo credential travels through the public Wisp relay.
export function connectAndroid(vm, port) {
  const streams = new Map();
  const send = (id, type, fields = {}) => port.postMessage({id, type, ...fields});
  function close(id, error) {
    const stream = streams.get(id);
    if (!stream) return;
    streams.delete(id);
    stream.abort.abort();
    stream.resume?.();
    send(id, 'close', error ? {error: String(error)} : {});
  }
  port.onmessage = async ({data}) => {
    const {id, type} = data ?? {};
    if (!Number.isSafeInteger(id) || id <= 0) return;
    if (type === 'connect') {
      if (data.port !== 80 || streams.size >= 32 || streams.has(id)) return send(id, 'close', {error: 'Connection refused'});
      const stream = {abort: new AbortController(), queued: 0, writes: Promise.resolve(), paused: false};
      streams.set(id, stream);
      try {
        const socket = await vm.connect(5797, {signal: stream.abort.signal});
        stream.writer = socket.writable.getWriter();
        send(id, 'connected');
        for await (const bytes of socket.readable) {
          if (stream.paused) await new Promise(resolve => { stream.resume = resolve; });
          if (!streams.has(id)) return;
          send(id, 'data', {bytes});
        }
        send(id, 'end');
        close(id);
      } catch (error) { close(id, error); }
      return;
    }
    const stream = streams.get(id);
    if (!stream) return;
    if (type === 'close') return close(id);
    if (type === 'pause') stream.paused = true;
    if (type === 'resume') { stream.paused = false; stream.resume?.(); stream.resume = null; }
    if (type === 'data') {
      if (!(data.bytes instanceof Uint8Array) || !stream.writer || stream.queued + data.bytes.length > 1024 * 1024) return close(id, 'Write buffer exceeded');
      stream.queued += data.bytes.length;
      stream.writes = stream.writes.then(() => stream.writer.write(data.bytes)).then(() => {
        stream.queued -= data.bytes.length;
        send(id, 'drain', {bytes: data.bytes.length});
      }).catch(error => close(id, error));
    }
    if (type === 'end') stream.writes = stream.writes.then(() => stream.writer.close()).catch(error => close(id, error));
  };
}
