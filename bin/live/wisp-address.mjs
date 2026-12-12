// SPDX-License-Identifier: MIT
// Copyright (C) 2026 Aditya Salunkhe
// Which addresses the local relay may connect to: public unicast addresses only. Private, loopback, link-local,
// shared (CGNAT), multicast, documentation, benchmarking and reserved ranges are refused, for IPv4 and IPv6.
import dns from "node:dns";
import net from "node:net";

const V4_REFUSED = [
	["0.0.0.0", 8], // this network
	["10.0.0.0", 8], // private
	["100.64.0.0", 10], // shared address space (CGNAT)
	["127.0.0.0", 8], // loopback
	["169.254.0.0", 16], // link-local
	["172.16.0.0", 12], // private
	["192.0.0.0", 24], // IETF protocol assignments
	["192.0.2.0", 24], // documentation
	["192.88.99.0", 24], // 6to4 relay anycast
	["192.168.0.0", 16], // private
	["198.18.0.0", 15], // benchmarking
	["198.51.100.0", 24], // documentation
	["203.0.113.0", 24], // documentation
	["224.0.0.0", 4], // multicast
	["240.0.0.0", 4], // reserved, and the broadcast address
].map(([a, bits]) => [v4ToInt(a), bits]);

function v4ToInt(ip) {
	return ip.split(".").reduce((n, part) => n * 256 + Number(part), 0);
}

function v4Public(n) {
	return !V4_REFUSED.some(([base, bits]) => Math.floor(n / 2 ** (32 - bits)) === Math.floor(base / 2 ** (32 - bits)));
}

/** An IPv6 address (no zone) as 16 bytes; an IPv4 tail (::ffff:1.2.3.4) is taken as its two last groups. */
function v6Bytes(ip) {
	let text = ip.toLowerCase();
	const dotted = /(\d+\.\d+\.\d+\.\d+)$/.exec(text);
	if (dotted) {
		const n = v4ToInt(dotted[1]);
		text = text.slice(0, dotted.index) + (Math.floor(n / 65536)).toString(16) + ":" + (n % 65536).toString(16);
	}
	const [head, tail] = text.split("::");
	const h = head ? head.split(":") : [];
	const t = tail === undefined ? [] : tail ? tail.split(":") : [];
	const groups = tail === undefined ? h : [...h, ...Array(8 - h.length - t.length).fill("0"), ...t];
	const out = new Uint8Array(16);
	groups.forEach((g, i) => {
		const v = parseInt(g, 16);
		out[2 * i] = v >> 8;
		out[2 * i + 1] = v & 255;
	});
	return out;
}

const startsWith = (b, prefix, bits) => {
	for (let i = 0; i < bits; i++) {
		const bit = (b[i >> 3] >> (7 - (i & 7))) & 1;
		const want = (prefix[i >> 3] >> (7 - (i & 7))) & 1;
		if (bit !== want) return false;
	}
	return true;
};
const P = (ip) => v6Bytes(ip);
// Inside global unicast (2000::/3), these are not reachable public hosts.
const V6_REFUSED_IN_GLOBAL = [
	[P("2001::"), 23], // IETF protocol assignments (Teredo, benchmarking, ORCHID and others)
	[P("2001:db8::"), 32], // documentation
	[P("2002::"), 16], // 6to4
	[P("3fff::"), 20], // documentation
];
const V4_MAPPED = P("::ffff:0:0");
const NAT64 = P("64:ff9b::");
const GLOBAL = P("2000::");

const v4Of = (b) => ((b[12] << 24) >>> 0) + (b[13] << 16) + (b[14] << 8) + b[15];

/** True when `ip` (an IPv4 or IPv6 address as text) is a public unicast address the relay may connect to. */
export function isPublicAddress(ip) {
	if (typeof ip !== "string") return false;
	const bare = ip.replace(/%.*$/, "");
	const family = net.isIP(bare);
	if (family === 4) return v4Public(v4ToInt(bare));
	if (family !== 6) return false;
	const b = v6Bytes(bare);
	// An IPv4 address in IPv6 form (mapped, or NAT64's well-known prefix): the IPv4 rules decide.
	if (startsWith(b, V4_MAPPED, 96) || startsWith(b, NAT64, 96)) return v4Public(v4Of(b));
	if (!startsWith(b, GLOBAL, 3)) return false;
	return !V6_REFUSED_IN_GLOBAL.some(([prefix, bits]) => startsWith(b, prefix, bits));
}

/**
 * A `lookup` for net.connect that answers only a name's public addresses, so the socket connects to an address that
 * was checked (no second resolution). A name with none fails with code EBLOCKED. `resolve` is dns.lookup's shape.
 */
export function publicLookup(resolve = dns.lookup) {
	return (hostname, options, callback) => {
		if (typeof options === "function") [callback, options] = [options, {}];
		const opts = typeof options === "number" ? { family: options } : { ...options };
		resolve(hostname, { ...opts, all: true }, (err, addresses) => {
			if (err) return callback(err);
			const ok = (addresses ?? []).filter((a) => isPublicAddress(a.address));
			if (!ok.length) {
				const e = new Error(`${hostname} has no public address`);
				e.code = "EBLOCKED";
				return callback(e);
			}
			if (opts.all) callback(null, ok);
			else callback(null, ok[0].address, ok[0].family);
		});
	};
}
