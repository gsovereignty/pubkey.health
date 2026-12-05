#!/usr/bin/env node
/* Rebroadcast a signed nostr note to every relay that can be found, with live statistics.

The note is sent exactly as it was signed: no key is needed. Relays are found by reading relay-list events (kind 10002,
NIP-65) from a few seed relays and keeping every relay that at least --min-users people list, plus the author's own list
and the seeds. Each relay is connected to, sent ["EVENT", note], and waited on for its OK; the answer is counted as it
comes in.

  node tools/broadcast_note.mjs                     # newest top-level note of the default author
  node tools/broadcast_note.mjs <npub|hex>          # newest top-level note of that author
  node tools/broadcast_note.mjs --id <note1|nevent|hex>
  options: --replies (a reply may be the newest note)  --min-users N (2)  --lists N (relay lists per seed, 500)
           --concurrency N (80)  --timeout S (15)  --out FILE (results as JSON)

Needs Node 18 or later; no packages. Node's own WebSocket is not used: it fails on relays whose TLS negotiates HTTP/2, so
a small client below speaks WebSocket over TLS held to HTTP/1.1, and its errors say what went wrong (DNS, refused, HTTP
status, certificate). */

import { createHash, randomBytes } from "node:crypto";
import { writeFileSync } from "node:fs";
import tls from "node:tls";
import net from "node:net";

// ---- a minimal WebSocket client (RFC 6455): text frames, ping/pong, close; same handlers as the browser API
class WebSocket {
  constructor(url) {
    const u = new URL(url), secure = u.protocol === "wss:", port = +u.port || (secure ? 443 : 80), key = randomBytes(16).toString("base64");
    this.onopen = this.onmessage = this.onerror = this.onclose = () => {};
    this.open = false; this.ended = false; this.buf = Buffer.alloc(0); this.parts = [];
    const opts = { host: u.hostname, port, servername: net.isIP(u.hostname) ? undefined : u.hostname, ALPNProtocols: ["http/1.1"] };
    this.sock = secure ? tls.connect(opts) : net.connect(opts);
    this.sock.setNoDelay(true);
    this.sock.on(secure ? "secureConnect" : "connect", () => this.sock.write(
      `GET ${u.pathname || "/"}${u.search} HTTP/1.1\r\nHost: ${u.host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n` +
      `Sec-WebSocket-Key: ${key}\r\nSec-WebSocket-Version: 13\r\nUser-Agent: nostr-broadcast\r\n\r\n`));
    this.sock.on("data", (d) => this.data(d));
    this.sock.on("error", (e) => this.end(e.code || e.message));
    this.sock.on("close", () => this.end(this.open ? "closed by relay" : "connection closed during handshake"));
  }
  end(reason, code) {
    if (this.ended) return; this.ended = true;
    if (reason && !this.open) this.onerror({ message: reason });
    this.onclose({ code: code || 1006, reason: reason || "" });
    this.sock.destroy();
  }
  data(d) {
    this.buf = Buffer.concat([this.buf, d]);
    if (!this.open) {
      const i = this.buf.indexOf("\r\n\r\n"); if (i < 0) return;
      const status = this.buf.subarray(0, i).toString().split("\r\n")[0];
      if (!/^HTTP\/1\.1 101/.test(status)) return this.end("HTTP " + (status.split(" ")[1] || "?"));
      this.open = true; this.buf = this.buf.subarray(i + 4); this.onopen();
    }
    while (this.buf.length >= 2) {
      const b0 = this.buf[0], b1 = this.buf[1]; let len = b1 & 127, off = 2;
      if (len === 126) { if (this.buf.length < 4) return; len = this.buf.readUInt16BE(2); off = 4; }
      else if (len === 127) { if (this.buf.length < 10) return; len = Number(this.buf.readBigUInt64BE(2)); off = 10; }
      const masked = b1 & 128, mask = masked ? this.buf.subarray(off, off + 4) : null; if (masked) off += 4;
      if (this.buf.length < off + len) return;
      const payload = Buffer.from(this.buf.subarray(off, off + len)); this.buf = this.buf.subarray(off + len);
      if (mask) for (let k = 0; k < payload.length; k++) payload[k] ^= mask[k & 3];
      const op = b0 & 15;
      if (op === 1 || op === 2 || op === 0) { this.parts.push(payload); if (b0 & 128) { const m = Buffer.concat(this.parts).toString(); this.parts = []; this.onmessage({ data: m }); } }
      else if (op === 9) this.frame(10, payload);
      else if (op === 8) return this.end(payload.length > 2 ? payload.subarray(2).toString() : "", payload.length >= 2 ? payload.readUInt16BE(0) : 1005);
    }
  }
  frame(op, payload) {
    if (this.ended) return;
    const len = payload.length, head = len < 126 ? 2 : len < 65536 ? 4 : 10, out = Buffer.alloc(head + 4 + len), mask = randomBytes(4);
    out[0] = 128 | op;
    if (len < 126) out[1] = 128 | len; else if (len < 65536) { out[1] = 128 | 126; out.writeUInt16BE(len, 2); } else { out[1] = 128 | 127; out.writeBigUInt64BE(BigInt(len), 2); }
    mask.copy(out, head);
    for (let k = 0; k < len; k++) out[head + 4 + k] = payload[k] ^ mask[k & 3];
    this.sock.write(out);
  }
  send(text) { this.frame(1, Buffer.from(text)); }
  close() { try { this.frame(8, Buffer.from([3, 232])); } catch {} this.end(); }
}

const DEFAULT_AUTHOR = "d91191e30e00444b942c0e82cad470b32af171764c2275bee0bd99377efd4075";
const SEEDS = ["wss://relay.primal.net", "wss://nos.lol", "wss://relay.damus.io", "wss://pyramid.fiatjaf.com",
  "wss://relay.snort.social", "wss://nostr.mom", "wss://offchain.pub", "wss://relay.nostr.net", "wss://relay.ditto.pub",
  "wss://nostr.bitcoiner.social", "wss://relay.coinos.io", "wss://relay.fountain.fm", "wss://nostr.data.haus"];

// ---- arguments
const argv = process.argv.slice(2), opt = { replies: false, minUsers: 2, lists: 500, concurrency: 80, timeout: 15, out: null };
let author = DEFAULT_AUTHOR, noteId = null;
for (let i = 0; i < argv.length; i++) {
  const a = argv[i], next = () => argv[++i];
  if (a === "--id") noteId = decodeId(next());
  else if (a === "--replies") opt.replies = true;
  else if (a === "--min-users") opt.minUsers = +next();
  else if (a === "--lists") opt.lists = +next();
  else if (a === "--concurrency") opt.concurrency = +next();
  else if (a === "--timeout") opt.timeout = +next();
  else if (a === "--out") opt.out = next();
  else if (a === "-h" || a === "--help") { console.log("see the comment at the top of " + process.argv[1]); process.exit(0); }
  else author = decodeId(a);
}

// ---- bech32 (npub, note, nevent, nprofile)
function decodeId(s) {
  if (/^[0-9a-f]{64}$/i.test(s)) return s.toLowerCase();
  const CH = "qpzry9x8gf2tvdw0s3jn54khce6mua7l", str = s.toLowerCase().replace(/^nostr:/, ""), pos = str.lastIndexOf("1");
  const words = [...str.slice(pos + 1, -6)].map((c) => CH.indexOf(c));
  if (pos < 1 || words.some((w) => w < 0)) throw new Error("not a hex id or bech32 string: " + s);
  let acc = 0, bits = 0; const bytes = [];
  for (const w of words) { acc = (acc << 5) | w; bits += 5; while (bits >= 8) { bits -= 8; bytes.push((acc >> bits) & 255); } }
  const hrp = str.slice(0, pos);
  if (hrp === "npub" || hrp === "note") return Buffer.from(bytes).toString("hex");
  for (let i = 0; i + 1 < bytes.length; i += 2 + bytes[i + 1]) if (bytes[i] === 0) return Buffer.from(bytes.slice(i + 2, i + 34)).toString("hex");
  throw new Error("no id in " + s);
}

// ---- one subscription on one relay: collects events until EOSE, close or timeout
function query(url, filter, seconds = 12) {
  return new Promise((done) => {
    const events = []; let ws, finished = false;
    const finish = () => { if (finished) return; finished = true; clearTimeout(t); try { ws.close(); } catch {} done(events); };
    const t = setTimeout(finish, seconds * 1000);
    try { ws = new WebSocket(url); } catch { return finish(); }
    ws.onopen = () => ws.send(JSON.stringify(["REQ", "q", filter]));
    ws.onmessage = (m) => { try { const d = JSON.parse(m.data); if (d[0] === "EVENT") events.push(d[2]); else if (d[0] === "EOSE" || d[0] === "CLOSED") finish(); } catch {} };
    ws.onerror = finish; ws.onclose = finish;
  });
}
const queryAll = async (filter, relays = SEEDS) => (await Promise.all(relays.map((r) => query(r, filter)))).flat();

const idOf = (e) => createHash("sha256").update(JSON.stringify([0, e.pubkey, e.created_at, e.kind, e.tags, e.content])).digest("hex");
const validId = (e) => e && typeof e.id === "string" && idOf(e) === e.id;

function normalise(u) {
  u = String(u).trim().toLowerCase().replace(/\/+$/, "");
  if (!/^wss:\/\/[a-z0-9.-]+\.[a-z]{2,}(:\d+)?(\/[\w./~-]*)?$/.test(u)) return null;
  if (/localhost|\.onion|\.local\b|\/\/\d+\.\d+\.\d+\.\d+/.test(u)) return null;
  return u;
}

// ---- send the note to one relay and classify its answer
function publish(url, note, seconds) {
  return new Promise((done) => {
    let ws, finished = false, opened = false;
    const finish = (status, reason) => { if (finished) return; finished = true; clearTimeout(t); try { ws.close(); } catch {} done({ url, status, reason }); };
    const t = setTimeout(() => finish("timeout", opened ? "no OK within " + seconds + "s" : "connect took over " + seconds + "s"), seconds * 1000);
    try { ws = new WebSocket(url); } catch (e) { return finish("connect", e.message); }
    ws.onopen = () => { opened = true; ws.send(JSON.stringify(["EVENT", note])); };
    ws.onmessage = (m) => {
      let d; try { d = JSON.parse(m.data); } catch { return; }
      if (d[0] === "OK" && d[1] === note.id) {
        const msg = String(d[3] || "");
        if (d[2] === true) finish(/^duplicate/i.test(msg) ? "duplicate" : "ok", msg);
        else finish("rejected", msg || "rejected without a reason");
      } else if (d[0] === "NOTICE" && /auth|restrict|paid|whitelist|not allowed/i.test(String(d[1]))) finish("rejected", String(d[1]));
    };
    ws.onerror = (e) => finish(opened ? "closed" : "connect", e.message || "could not connect");
    ws.onclose = (e) => finish(opened ? "closed" : "connect", opened ? "closed before OK" + (e.reason ? ": " + e.reason : "") : e.reason || "could not connect");
  });
}

// ---- live display
const tty = process.stderr.isTTY, C = tty ? { g: "\x1b[32m", y: "\x1b[33m", r: "\x1b[31m", d: "\x1b[2m", b: "\x1b[1m", x: "\x1b[0m" } : { g: "", y: "", r: "", d: "", b: "", x: "" };
const log = (s) => process.stderr.write(s + "\n");
const reasonKey = (r) => r.status + ": " + (r.reason || "").replace(/wss?:\/\/\S+/g, "").split(/[:.]/)[0].slice(0, 60).trim();

async function main() {
  log(`${C.b}1. Finding the note${C.x}`);
  let note;
  if (noteId) note = (await queryAll({ ids: [noteId] })).find(validId);
  else {
    const notes = (await queryAll({ kinds: [1], authors: [author], limit: 20 })).filter(validId)
      .filter((e) => opt.replies || !e.tags.some((t) => t[0] === "e"));
    note = notes.sort((a, b) => b.created_at - a.created_at)[0];
  }
  if (!note) { log(C.r + "No note found on the seed relays." + C.x); process.exit(1); }
  log(`   ${note.id}  ${new Date(note.created_at * 1000).toLocaleString()}`);
  log(`   ${C.d}${note.content.replace(/\s+/g, " ").slice(0, 110)}${C.x}`);

  log(`${C.b}2. Finding relays${C.x}`);
  const lists = await Promise.all(SEEDS.map((r) => query(r, { kinds: [10002], limit: opt.lists }, 20)));
  const byAuthor = new Map(), count = new Map();
  for (const e of lists.flat()) if (e?.tags && (!byAuthor.has(e.pubkey) || byAuthor.get(e.pubkey).created_at < e.created_at)) byAuthor.set(e.pubkey, e);
  for (const e of byAuthor.values()) for (const u of new Set(e.tags.filter((t) => t[0] === "r").map((t) => normalise(t[1])).filter(Boolean))) count.set(u, (count.get(u) || 0) + 1);
  const own = byAuthor.get(note.pubkey) ?? (await queryAll({ kinds: [10002], authors: [note.pubkey], limit: 1 })).sort((a, b) => b.created_at - a.created_at)[0];
  const ownRelays = own ? own.tags.filter((t) => t[0] === "r").map((t) => normalise(t[1])).filter(Boolean) : [];
  const relays = [...new Set([...SEEDS, ...ownRelays, ...[...count].filter(([, n]) => n >= opt.minUsers).sort((a, b) => b[1] - a[1]).map(([u]) => u)])];
  log(`   ${byAuthor.size} relay lists read, ${count.size} relays named, ${relays.length} to try (listed by ${opt.minUsers}+ people, plus seeds and the author's own ${ownRelays.length})`);

  log(`${C.b}3. Broadcasting${C.x}`);
  const tally = { ok: 0, duplicate: 0, rejected: 0, connect: 0, timeout: 0, closed: 0 }, reasons = new Map(), results = [];
  const started = Date.now(); let next = 0, running = 0, drawn = 0;
  const draw = (final = false) => {
    const done = results.length, secs = (Date.now() - started) / 1000;
    const lines = [
      `   ${done}/${relays.length} done, ${running} in flight, ${(done / Math.max(secs, 0.1)).toFixed(1)}/s, ${secs.toFixed(0)}s`,
      `   ${C.g}accepted ${tally.ok}  already had it ${tally.duplicate}${C.x}  ${C.y}rejected ${tally.rejected}${C.x}  ${C.r}no connection ${tally.connect}  timed out ${tally.timeout}  dropped ${tally.closed}${C.x}`,
      ...[...reasons].sort((a, b) => b[1] - a[1]).slice(0, final ? 15 : 6).map(([k, n]) => `   ${C.d}${String(n).padStart(5)}  ${k}${C.x}`)];
    if (tty) { process.stderr.write((drawn ? `\x1b[${drawn}A` : "") + lines.map((l) => "\x1b[2K" + l).join("\n") + "\n"); drawn = lines.length; }
    else if (final) log(lines.join("\n"));
    else if (done % 50 === 0) log(lines.slice(0, 2).join("\n"));
  };
  const timer = tty ? setInterval(draw, 200) : null;
  await new Promise((allDone) => {
    const launch = () => {
      while (running < opt.concurrency && next < relays.length) {
        const url = relays[next++]; running++;
        publish(url, note, opt.timeout).then((r) => {
          running--; results.push(r); tally[r.status]++;
          if (r.status !== "ok" && r.status !== "duplicate") reasons.set(reasonKey(r), (reasons.get(reasonKey(r)) || 0) + 1);
          if (!tty) draw();
          if (results.length === relays.length) allDone(); else launch();
        });
      }
    };
    launch();
  });
  if (timer) clearInterval(timer);
  draw(true);
  if (opt.out) { writeFileSync(opt.out, JSON.stringify({ note: note.id, at: new Date().toISOString(), results }, null, 1)); log(`   results written to ${opt.out}`); }
  log(`${C.b}${tally.ok + tally.duplicate} of ${relays.length} relays now hold note ${note.id.slice(0, 12)}…${C.x}`);
  process.exit(0);
}
main().catch((e) => { log(C.r + e.stack + C.x); process.exit(1); });
