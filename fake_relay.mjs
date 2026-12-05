// A nostr relay for trying the page's spend events on this machine, without publishing to public relays.
//
//     node fake_relay.mjs [port]      (8790 by default)
//     then http://127.0.0.1:8767/?relay=ws://127.0.0.1:8790&nostr=on
//
// It keeps what it is sent in memory, checks each event's id and BIP-340 signature as a real relay does, answers OK, sends what it has to a REQ
// (kinds, ids, authors, since and single-letter tag filters) and then EOSE, and passes each new event on to every open subscription. It logs each event it takes or refuses.
import { createServer } from "node:http";
import { createHash } from "node:crypto";

const port = Number(process.argv[2]) || 8790;
const P = 2n ** 256n - 2n ** 32n - 977n;
const N = 0xfffffffffffffffffffffffffffffffebaaedce6af48a03bbfd25e8cd0364141n;
const G = [0x79be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798n, 0x483ada7726a3c4655da4fbfc0e1108a8fd17b448a68554199c47d08ffb10d4b8n];
const mod = (a, m = P) => ((a % m) + m) % m;
const pow = (b, e, m = P) => { let r = 1n; for (b = mod(b, m); e > 0n; e >>= 1n, b = (b * b) % m) if (e & 1n) r = (r * b) % m; return r; };
const inv = (a) => pow(a, P - 2n);
const add = (a, b) => {
  if (!a) return b;
  if (!b) return a;
  if (a[0] === b[0] && mod(a[1] + b[1]) === 0n) return null;
  const l = a[0] === b[0] ? mod(3n * a[0] * a[0] * inv(2n * a[1])) : mod((b[1] - a[1]) * inv(b[0] - a[0]));
  const x = mod(l * l - a[0] - b[0]);
  return [x, mod(l * (a[0] - x) - a[1])];
};
const mul = (k, q) => { let r = null; for (; k > 0n; k >>= 1n, q = add(q, q)) if (k & 1n) r = add(r, q); return r; };
const sha = (...parts) => createHash("sha256").update(Buffer.concat(parts)).digest();
const tagged = (tag, ...parts) => { const t = sha(Buffer.from(tag)); return sha(t, t, ...parts); };
const big = (b) => BigInt("0x" + Buffer.from(b).toString("hex"));

function verify(pubkey, msg, sig) {          // BIP-340
  const x = big(pubkey);
  if (x >= P) return false;
  const y0 = pow(mod(x ** 3n + 7n), (P + 1n) / 4n);
  if (mod(y0 * y0) !== mod(x ** 3n + 7n)) return false;
  const point = [x, y0 % 2n === 0n ? y0 : P - y0];
  const r = big(sig.subarray(0, 32)), s = big(sig.subarray(32));
  if (r >= P || s >= N) return false;
  const e = mod(big(tagged("BIP0340/challenge", sig.subarray(0, 32), pubkey, msg)), N);
  const R = add(mul(s, G), mul(N - e, point));
  return !!R && R[1] % 2n === 0n && R[0] === r;
}
function valid(e) {
  try {
    const id = createHash("sha256").update(JSON.stringify([0, e.pubkey, e.created_at, e.kind, e.tags, e.content])).digest("hex");
    if (id !== e.id) return "invalid: id";
    return verify(Buffer.from(e.pubkey, "hex"), Buffer.from(e.id, "hex"), Buffer.from(e.sig, "hex")) ? "" : "invalid: signature";
  } catch (error) { return "invalid: " + error.message; }
}
const tagsMatch = (f, e) => Object.keys(f).filter((k) => /^#.$/.test(k)).every((k) => e.tags.some((t) => t[0] === k[1] && f[k].includes(t[1])));
const matches = (f, e) => (!f.kinds || f.kinds.includes(e.kind)) && (!f.ids || f.ids.includes(e.id)) && (!f.authors || f.authors.includes(e.pubkey))
  && tagsMatch(f, e) && (!f.since || e.created_at >= f.since);

// WebSocket, the little of it needed: text frames, close, ping
const events = [], subs = new Set();
function frame(text) {
  const body = Buffer.from(text);
  const head = body.length < 126 ? Buffer.from([0x81, body.length])
    : body.length < 65536 ? Buffer.from([0x81, 126, body.length >> 8, body.length & 255])
    : Buffer.concat([Buffer.from([0x81, 127]), (() => { const b = Buffer.alloc(8); b.writeBigUInt64BE(BigInt(body.length)); return b; })()]);
  return Buffer.concat([head, body]);
}
const server = createServer((_, res) => res.end("fake relay\n"));
server.on("upgrade", (req, socket) => {
  const accept = createHash("sha1").update(req.headers["sec-websocket-key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest("base64");
  socket.write(`HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ${accept}\r\n\r\n`);
  const client = { send: (msg) => socket.write(frame(JSON.stringify(msg))), filters: new Map() };
  subs.add(client);
  let buffer = Buffer.alloc(0);
  socket.on("data", (chunk) => {
    buffer = Buffer.concat([buffer, chunk]);
    for (;;) {
      if (buffer.length < 2) return;
      const op = buffer[0] & 15;
      let len = buffer[1] & 127, at = 2;
      if (len === 126) { len = buffer.readUInt16BE(2); at = 4; } else if (len === 127) { len = Number(buffer.readBigUInt64BE(2)); at = 10; }
      if (buffer.length < at + 4 + len) return;
      const mask = buffer.subarray(at, at + 4), data = Buffer.from(buffer.subarray(at + 4, at + 4 + len)).map((b, i) => b ^ mask[i % 4]);
      buffer = buffer.subarray(at + 4 + len);
      if (op === 8) { socket.end(); return; }
      if (op === 1) take(client, data.toString());
    }
  });
  socket.on("close", () => subs.delete(client));
  socket.on("error", () => subs.delete(client));
});
function take(client, text) {
  let msg;
  try { msg = JSON.parse(text); } catch { return; }
  if (msg[0] === "REQ") {
    const [, id, ...filters] = msg;
    client.filters.set(id, filters);
    for (const e of events) if (filters.some((f) => matches(f, e))) client.send(["EVENT", id, e]);
    client.send(["EOSE", id]);
    console.log(`REQ ${id} ${JSON.stringify(filters)}: ${events.length} held`);
  } else if (msg[0] === "CLOSE") client.filters.delete(msg[1]);
  else if (msg[0] === "EVENT") {
    const e = msg[1], why = valid(e);
    client.send(["OK", e.id, !why, why]);
    if (why) { console.log(`refused ${e.id}: ${why}`); return; }
    if (events.some((have) => have.id === e.id)) return;
    events.push(e);
    const tag = (name) => (e.tags.find((t) => t[0] === name) || [])[1];
    console.log(`took ${e.id.slice(0, 16)}… kind ${e.kind} from ${e.pubkey.slice(0, 12)}…: ` + (tag("spend") ? `${tag("d")} spent by ${tag("spend")} at height ${tag("height")}`
      : JSON.stringify(e.content).slice(0, 80)));
    for (const other of subs) for (const [id, filters] of other.filters) if (filters.some((f) => matches(f, e))) other.send(["EVENT", id, e]);
  }
}
server.listen(port, "127.0.0.1", () => console.log(`fake relay on ws://127.0.0.1:${port}`));
