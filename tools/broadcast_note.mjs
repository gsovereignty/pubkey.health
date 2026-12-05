#!/usr/bin/env node
/* Rebroadcast signed nostr notes to every relay that can be found, with live statistics.

Notes are sent exactly as they were signed: no key is needed. Relays are found by reading relay-list events (kind 10002,
NIP-65) from a few seed relays and keeping every relay that at least --min-users people list, plus the author's own list
and the seeds. Each relay gets one connection; the notes are sent on it one at a time, each waited on for its OK, and every
answer is counted as it comes in.

  node tools/broadcast_note.mjs                     # newest top-level note of the default author
  node tools/broadcast_note.mjs <npub|hex>          # newest top-level note of that author
  node tools/broadcast_note.mjs --days 30           # every note (replies included) of the last 30 days
  node tools/broadcast_note.mjs --id <note1|nevent|hex> [--id ...]
  options: --replies (a reply may be the newest note)  --min-users N (2)  --lists N (relay lists per seed, 500)
           --concurrency N (80)  --timeout S (15)  --out FILE (results as JSON)
           --relays FILE (send to these relays, one per line, instead of finding them)
           --delay MS (wait between notes on one relay, 0)
  A relay that answers rate-limited gets the same note again after a growing pause, up to three more times.

Needs Node 18 or later; no packages. Node's own WebSocket is not used: it fails on relays whose TLS negotiates HTTP/2, so
a small client below speaks WebSocket over TLS held to HTTP/1.1, and its errors say what went wrong (DNS, refused, HTTP
status, certificate). */

/* Host-name lookups run on libuv's thread pool, 4 threads by default: a few dozen dead domains, each slow to fail,
would hold all four, and live relays waiting behind them would time out before connecting. The pool is made only on
first use, so setting its size here, before any lookup, still takes effect. */
process.env.UV_THREADPOOL_SIZE ||= "128";

import { createHash, randomBytes } from "node:crypto";
import { readFileSync, writeFileSync } from "node:fs";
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
const argv = process.argv.slice(2), opt = { replies: false, days: 0, minUsers: 2, lists: 500, concurrency: 80, timeout: 15, out: null, relays: null, delay: 0 };
let author = DEFAULT_AUTHOR; const noteIds = [];
for (let i = 0; i < argv.length; i++) {
  const a = argv[i], next = () => argv[++i];
  if (a === "--id") noteIds.push(decodeId(next()));
  else if (a === "--days") opt.days = +next();
  else if (a === "--replies") opt.replies = true;
  else if (a === "--min-users") opt.minUsers = +next();
  else if (a === "--lists") opt.lists = +next();
  else if (a === "--concurrency") opt.concurrency = +next();
  else if (a === "--timeout") opt.timeout = +next();
  else if (a === "--out") opt.out = next();
  else if (a === "--relays") opt.relays = next();
  else if (a === "--delay") opt.delay = +next();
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

// every event matching the filter on the seed relays, paging back with `until` past each relay's page limit
async function queryPaged(filter, relays = SEEDS) {
  const found = new Map();
  await Promise.all(relays.map(async (r) => {
    let until = filter.until;
    for (let page = 0; page < 50; page++) {
      const got = await query(r, { ...filter, ...(until ? { until } : {}), limit: 500 }, 20);
      for (const e of got) found.set(e.id, e);
      if (!got.length) break;
      const oldest = Math.min(...got.map((e) => e.created_at));
      if (until && oldest >= until) break;
      until = oldest - 1;
      if (filter.since && until < filter.since) break;
    }
  }));
  return [...found.values()];
}

const idOf = (e) => createHash("sha256").update(JSON.stringify([0, e.pubkey, e.created_at, e.kind, e.tags, e.content])).digest("hex");
const validId = (e) => e && typeof e.id === "string" && idOf(e) === e.id;

function normalise(u) {
  u = String(u).trim().toLowerCase().replace(/\/+$/, "");
  if (!/^wss:\/\/[a-z0-9.-]+\.[a-z]{2,}(:\d+)?(\/[\w./~-]*)?$/.test(u)) return null;
  if (/localhost|\.onion|\.local\b|\/\/\d+\.\d+\.\d+\.\d+/.test(u)) return null;
  return u;
}

/* ---- send the notes to one relay, one at a time on one connection, and classify each answer.
onSend(status, reason) is called once per note as its answer arrives; the result says how the connection went. */
function publish(url, notes, seconds, onSend) {
  return new Promise((done) => {
    let ws, finished = false, opened = false, i = 0, timer = null, misses = 0, tries = 0;
    const answer = (status, reason) => {
      clearTimeout(timer);
      if (status === "rejected" && /rate.?limit|too (many|fast)|slow down/i.test(reason) && tries < 3) {   // same note again, later
        tries++; timer = setTimeout(sendNext, Math.max(opt.delay, 1000) * 2 ** tries); return;
      }
      onSend(status, reason); i++; tries = 0;
      if (opt.delay && i < notes.length) timer = setTimeout(sendNext, opt.delay); else sendNext();
    };
    const finish = (conn, reason) => {
      if (finished) return; finished = true; clearTimeout(timer);
      // notes not yet answered: never sent if the relay could not be reached, otherwise cut off
      const left = notes.length - i;
      if (opened) for (; i < notes.length; i++) onSend(conn === "done" ? "timeout" : "closed", reason);
      try { ws.close(); } catch {} done({ url, conn, reason, unsent: opened ? 0 : left });
    };
    const sendNext = () => {
      if (finished) return;
      if (i >= notes.length) return finish("done", "");
      ws.send(JSON.stringify(["EVENT", notes[i]]));
      timer = setTimeout(() => {           // two notes in a row without an OK: the relay is not answering, stop
        if (++misses >= 2) return finish("done", "no OK within " + seconds + "s");
        answer("timeout", "no OK within " + seconds + "s");
      }, seconds * 1000);
    };
    timer = setTimeout(() => finish(opened ? "done" : "timeout", "connect took over " + seconds + "s"), seconds * 1000);
    try { ws = new WebSocket(url); } catch (e) { return finish("connect", e.message); }
    ws.onopen = () => { opened = true; clearTimeout(timer); sendNext(); };
    ws.onmessage = (m) => {
      let d; try { d = JSON.parse(m.data); } catch { return; }
      if (d[0] === "OK" && notes[i] && d[1] === notes[i].id) {
        misses = 0;
        const msg = String(d[3] || "");
        if (d[2] === true || /^duplicate/i.test(msg)) answer(/^duplicate/i.test(msg) ? "duplicate" : "ok", msg);
        else answer("rejected", msg || "rejected without a reason");
      } else if (d[0] === "NOTICE" && /auth|restrict|paid|whitelist|not allowed/i.test(String(d[1]))) finish("closed", String(d[1]));
    };
    ws.onerror = (e) => finish(opened ? "closed" : "connect", e.message || "could not connect");
    ws.onclose = (e) => finish(opened ? "closed" : "connect", opened ? "closed before OK" + (e.reason ? ": " + e.reason : "") : e.reason || "could not connect");
  });
}

// ---- live display
const tty = process.stderr.isTTY, C = tty ? { g: "\x1b[32m", y: "\x1b[33m", r: "\x1b[31m", d: "\x1b[2m", b: "\x1b[1m", x: "\x1b[0m" } : { g: "", y: "", r: "", d: "", b: "", x: "" };
const log = (s) => process.stderr.write(s + "\n");
const reasonKey = (status, reason) => status + ": " + (reason || "").replace(/wss?:\/\/\S+/g, "").split(/[:.]/)[0].slice(0, 60).trim();
const short = (s) => s.replace(/\s+/g, " ").slice(0, 90);

async function main() {
  log(`${C.b}1. Finding notes${C.x}`);
  let notes;
  if (noteIds.length) notes = (await queryAll({ ids: noteIds })).filter(validId);
  else if (opt.days) notes = (await queryPaged({ kinds: [1], authors: [author], since: Math.floor(Date.now() / 1000) - opt.days * 86400 })).filter(validId);
  else notes = (await queryAll({ kinds: [1], authors: [author], limit: 20 })).filter(validId)
    .filter((e) => opt.replies || !e.tags.some((t) => t[0] === "e")).sort((a, b) => b.created_at - a.created_at).slice(0, 1);
  notes = [...new Map(notes.map((e) => [e.id, e])).values()].sort((a, b) => a.created_at - b.created_at);
  if (!notes.length) { log(C.r + "No notes found on the seed relays." + C.x); process.exit(1); }
  const replies = notes.filter((e) => e.tags.some((t) => t[0] === "e")).length;
  log(`   ${notes.length} note${notes.length > 1 ? "s" : ""} (${replies} replies), ${new Date(notes[0].created_at * 1000).toLocaleString()} to ${new Date(notes.at(-1).created_at * 1000).toLocaleString()}`);
  for (const e of notes.slice(-5)) log(`   ${C.d}${e.id.slice(0, 12)}  ${short(e.content)}${C.x}`);
  if (notes.length > 5) log(`   ${C.d}… and ${notes.length - 5} older${C.x}`);

  log(`${C.b}2. Finding relays${C.x}`);
  let relays;
  if (opt.relays) {
    relays = [...new Set(readFileSync(opt.relays, "utf8").split(/\s+/).map(normalise).filter(Boolean))];
    log(`   ${relays.length} relays from ${opt.relays}`);
  } else {
  const lists = await Promise.all(SEEDS.map((r) => query(r, { kinds: [10002], limit: opt.lists }, 20)));
  const byAuthor = new Map(), count = new Map();
  for (const e of lists.flat()) if (e?.tags && (!byAuthor.has(e.pubkey) || byAuthor.get(e.pubkey).created_at < e.created_at)) byAuthor.set(e.pubkey, e);
  for (const e of byAuthor.values()) for (const u of new Set(e.tags.filter((t) => t[0] === "r").map((t) => normalise(t[1])).filter(Boolean))) count.set(u, (count.get(u) || 0) + 1);
  const pk = notes[0].pubkey;
  const own = byAuthor.get(pk) ?? (await queryAll({ kinds: [10002], authors: [pk], limit: 1 })).sort((a, b) => b.created_at - a.created_at)[0];
  const ownRelays = own ? own.tags.filter((t) => t[0] === "r").map((t) => normalise(t[1])).filter(Boolean) : [];
  relays = [...new Set([...SEEDS, ...ownRelays, ...[...count].filter(([, n]) => n >= opt.minUsers).sort((a, b) => b[1] - a[1]).map(([u]) => u)])];
  log(`   ${byAuthor.size} relay lists read, ${count.size} relays named, ${relays.length} to try (listed by ${opt.minUsers}+ people, plus seeds and the author's own ${ownRelays.length})`);
  }

  log(`${C.b}3. Broadcasting ${notes.length} note${notes.length > 1 ? "s" : ""} to ${relays.length} relays${C.x}`);
  const conn = { done: 0, connect: 0, timeout: 0, closed: 0 }, sends = { ok: 0, duplicate: 0, rejected: 0, timeout: 0, closed: 0 };
  const reasons = new Map(), results = [], held = new Map(notes.map((e) => [e.id, 0]));
  const bump = (k) => reasons.set(k, (reasons.get(k) || 0) + 1);
  const started = Date.now(); let next = 0, running = 0, drawn = 0, lastLogged = 0;
  const draw = (final = false) => {
    const done = results.length, secs = (Date.now() - started) / 1000, reached = conn.done + conn.closed;
    const lines = [
      `   relays ${done}/${relays.length} done, ${running} in flight, ${(done / Math.max(secs, 0.1)).toFixed(1)}/s, ${secs.toFixed(0)}s`,
      `   relays: ${C.g}reached ${reached}${C.x}  ${C.r}no connection ${conn.connect}  connect timed out ${conn.timeout}${C.x}`,
      `   notes sent: ${C.g}accepted ${sends.ok}  already had ${sends.duplicate}${C.x}  ${C.y}rejected ${sends.rejected}${C.x}  ${C.r}no OK ${sends.timeout}  cut off ${sends.closed}${C.x}`,
      ...[...reasons].sort((a, b) => b[1] - a[1]).slice(0, final ? 15 : 6).map(([k, n]) => `   ${C.d}${String(n).padStart(6)}  ${k}${C.x}`)];
    if (tty) { process.stderr.write((drawn ? `\x1b[${drawn}A` : "") + lines.map((l) => "\x1b[2K" + l).join("\n") + "\n"); drawn = lines.length; }
    else if (final) log(lines.join("\n"));
    else if (done - lastLogged >= 50) { lastLogged = done; log(lines.slice(0, 3).join("\n")); }
  };
  const timer = tty ? setInterval(draw, 200) : null;
  await new Promise((allDone) => {
    const launch = () => {
      while (running < opt.concurrency && next < relays.length) {
        const url = relays[next++], per = {}; let n = 0; running++;
        publish(url, notes, opt.timeout, (status, reason) => {
          const id = notes[n++].id; per[id] = [status, reason]; sends[status]++;
          if (status === "ok" || status === "duplicate") held.set(id, held.get(id) + 1); else bump("note " + reasonKey(status, reason));
        }).then((r) => {
          running--; conn[r.conn]++; r.notes = per; results.push(r);
          if (r.conn === "connect" || r.conn === "timeout") bump("relay " + reasonKey(r.conn, r.reason));
          if (!tty) draw();
          if (results.length === relays.length) allDone(); else launch();
        });
      }
    };
    launch();
  });
  if (timer) clearInterval(timer);
  draw(true);
  if (opt.out) { writeFileSync(opt.out, JSON.stringify({ notes: notes.map((e) => e.id), at: new Date().toISOString(), results }, null, 1)); log(`   results written to ${opt.out}`); }
  const h = [...held.values()];
  if (notes.length === 1) log(`${C.b}${h[0]} of ${relays.length} relays now hold note ${notes[0].id.slice(0, 12)}…${C.x}`);
  else log(`${C.b}${notes.length} notes: each is now on ${Math.min(...h)} to ${Math.max(...h)} of ${relays.length} relays (median ${h.sort((a, b) => a - b)[h.length >> 1]})${C.x}`);
  process.exit(0);
}
main().catch((e) => { log(C.r + e.stack + C.x); process.exit(1); });
