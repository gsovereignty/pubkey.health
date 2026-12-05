#!/usr/bin/env node
/* Rebroadcast signed nostr notes to every relay that can be found, with live statistics.

Notes are sent exactly as they were signed: no key is needed. Each run goes through four steps:

  1. Relays. Relay-list events (kind 10002, NIP-65) are read from seed relays, a few pages back on each, and every relay
     that at least --min-users people list is added to a registry kept between runs (--registry), with the author's own
     list and the seeds. The registry remembers when each relay last took a note and how it last failed, and a run skips
     relays that are not worth trying: ones that refused this author's notes for good reason twice (whitelists, payment,
     login, blocked pubkey or kind) within 30 days, and ones that failed three times running in a way that does not mend
     (no such domain, HTTP 404, a bad certificate), until a week has passed since they were last tried. --all tries them.
  2. Sending. Each relay gets one connection; the notes are sent on it one at a time, each waited on for its OK.
  3. Retrying. Whatever failed in a way that can mend (a timeout, a dropped connection, HTTP 429 or 5xx, rate-limited) is
     tried again after 30 seconds and again after 2 minutes, a second apart between notes (--retries, --no-retry).
  4. Checking. Every relay that was reached is asked for the notes by id, and a note counts as held only on a relay that
     sends it back (--no-verify skips this).

  node tools/broadcast_note.mjs                     # newest top-level note of the default author
  node tools/broadcast_note.mjs <npub|hex>          # newest top-level note of that author
  node tools/broadcast_note.mjs --last 10           # the 10 newest top-level notes (--replies to count replies too)
  node tools/broadcast_note.mjs --days 30           # every note (replies included) of the last 30 days
  node tools/broadcast_note.mjs --id <note1|nevent|hex> [--id ...]
  node tools/broadcast_note.mjs --last 10 --related # and every repost or mention of them, by anyone
  options: --replies (a reply may be the newest note)  --min-users N (2)  --lists N (relay lists per seed, 500)
           --concurrency N (80)  --timeout S (15)  --out FILE (results as JSON)
           --relays FILE (send to these relays, one per line, instead of finding them)
           --delay MS (wait between notes on one relay, 0)
           --registry FILE (~/.config/nostr-broadcast/relays.json)  --all (try relays the registry would skip)
           --retries N (2)  --no-retry  --no-verify  --list-pages N (pages of relay lists per seed, 3)
           --related (also send reposts, kinds 6 and 16, and notes that quote or mention the chosen notes: a q tag,
             an e tag marked mention, or a nostr:note1/nevent1 link in the text; plain replies are not mentions)
  A relay that answers rate-limited gets the same note again after a growing pause, up to three more times.

Needs Node 18 or later; no packages. Node's own WebSocket is not used: it fails on relays whose TLS negotiates HTTP/2, so
a small client below speaks WebSocket over TLS held to HTTP/1.1, and its errors say what went wrong (DNS, refused, HTTP
status, certificate). */

/* Host-name lookups run on libuv's thread pool, 4 threads by default: a few dozen dead domains, each slow to fail,
would hold all four, and live relays waiting behind them would time out before connecting. The pool is made only on
first use, so setting its size here, before any lookup, still takes effect. */
process.env.UV_THREADPOOL_SIZE ||= "128";

import { createHash, randomBytes } from "node:crypto";
import { readFileSync, writeFileSync, mkdirSync, existsSync, renameSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join } from "node:path";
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
const argv = process.argv.slice(2), opt = { replies: false, days: 0, minUsers: 2, lists: 500, listPages: 3, concurrency: 80, timeout: 15,
  out: null, relays: null, delay: 0, registry: join(homedir(), ".config", "nostr-broadcast", "relays.json"), all: false, retries: 2, verify: true };
let author = DEFAULT_AUTHOR; const noteIds = [];
for (let i = 0; i < argv.length; i++) {
  const a = argv[i], next = () => argv[++i];
  if (a === "--id") noteIds.push(decodeId(next()));
  else if (a === "--days") opt.days = +next();
  else if (a === "--last") opt.last = +next();
  else if (a === "--related") opt.related = true;
  else if (a === "--replies") opt.replies = true;
  else if (a === "--min-users") opt.minUsers = +next();
  else if (a === "--lists") opt.lists = +next();
  else if (a === "--concurrency") opt.concurrency = +next();
  else if (a === "--timeout") opt.timeout = +next();
  else if (a === "--out") opt.out = next();
  else if (a === "--relays") opt.relays = next();
  else if (a === "--delay") opt.delay = +next();
  else if (a === "--registry") opt.registry = next();
  else if (a === "--all") opt.all = true;
  else if (a === "--retries") opt.retries = +next();
  else if (a === "--no-retry") opt.retries = 0;
  else if (a === "--no-verify") opt.verify = false;
  else if (a === "--list-pages") opt.listPages = +next();
  else if (a === "-h" || a === "--help") { console.log("see the comment at the top of " + process.argv[1]); process.exit(0); }
  else author = decodeId(a);
}

// ---- bech32 (npub, note, nevent, nprofile)
function encodeNote(hex) {
  const CH = "qpzry9x8gf2tvdw0s3jn54khce6mua7l", G = [0x3b6a57b2, 0x26508e6d, 0x1ea119fa, 0x3d4233dd, 0x2a1462b3];
  const words = []; let acc = 0, bits = 0;
  for (const b of Buffer.from(hex, "hex")) { acc = (acc << 8) | b; bits += 8; while (bits >= 5) { bits -= 5; words.push((acc >> bits) & 31); } }
  if (bits) words.push((acc << (5 - bits)) & 31);
  const polymod = (v) => { let c = 1; for (const x of v) { const top = c >> 25; c = ((c & 0x1ffffff) << 5) ^ x; for (let i = 0; i < 5; i++) if ((top >> i) & 1) c ^= G[i]; } return c; };
  const hrp = [..."note"].map((c) => c.charCodeAt(0)), mod = polymod([...hrp.map((c) => c >> 5), 0, ...hrp.map((c) => c & 31), ...words, 0, 0, 0, 0, 0, 0]) ^ 1;
  return "note1" + [...words, ...Array.from({ length: 6 }, (_, i) => (mod >> (5 * (5 - i))) & 31)].map((w) => CH[w]).join("");
}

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
async function queryPaged(filter, relays = SEEDS, pages = 50) {
  const found = new Map();
  await Promise.all(relays.map(async (r) => {
    let until = filter.until;
    for (let page = 0; page < pages; page++) {
      const got = await query(r, { ...filter, ...(until ? { until } : {}), limit: filter.limit || 500 }, 20);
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

// ---- what a failure means
const RATE = /rate.?limit|too (many|fast)|slow down/i;
// a refusal that will be the same next time, for this author: policy, not load
const FOR_GOOD = /blocked|restricted|white-?list|not allowed|not admitted|permission|pay|paid|admission|auth-required|not accepted|unsupported|group|member|identity|top-?up|spam/i;
// a connection failure that does not mend by itself
const DEAD = /^(ENOTFOUND|HTTP (?!408|429)[1-4]\d\d|ERR_TLS|ERR_SSL|CERT|UNABLE_TO|DEPTH_ZERO|SELF_SIGNED)/;
const sendCanMend = (status, reason) => status === "timeout" || status === "closed" || (status === "rejected" && RATE.test(reason));
const connCanMend = (conn, reason) => (conn === "timeout" || conn === "connect") && !DEAD.test(reason || "");

// ---- the registry of relays, kept between runs
const DAY = 86400000;
function loadRegistry() {
  try { return JSON.parse(readFileSync(opt.registry, "utf8")); } catch { return { relays: {} }; }
}
function saveRegistry(reg) {
  mkdirSync(dirname(opt.registry), { recursive: true });
  writeFileSync(opt.registry + ".tmp", JSON.stringify(reg, null, 1)); renameSync(opt.registry + ".tmp", opt.registry);
}
function skipReason(entry, pubkey, now) {
  if (!entry || opt.all) return null;
  const refused = entry.refused?.[pubkey];
  if (refused && refused.count >= 2 && now - Date.parse(refused.at) < 30 * DAY) return "refuses this author: " + refused.reason;
  if (entry.deadCount >= 3 && now - Date.parse(entry.lastTried) < 7 * DAY) return "dead: " + entry.deadReason;
  return null;
}

// ---- run fn over items, n at a time
async function pool(items, n, fn) {
  let next = 0;
  await Promise.all(Array.from({ length: Math.min(n, items.length) }, async () => { while (next < items.length) await fn(items[next++]); }));
}

// ---- live display
const tty = process.stderr.isTTY, C = tty ? { g: "\x1b[32m", y: "\x1b[33m", r: "\x1b[31m", d: "\x1b[2m", b: "\x1b[1m", x: "\x1b[0m" } : { g: "", y: "", r: "", d: "", b: "", x: "" };
const log = (s) => process.stderr.write(s + "\n");
const reasonKey = (status, reason) => status + ": " + (reason || "").replace(/wss?:\/\/\S+/g, "").split(/[:.]/)[0].slice(0, 60).trim();
const short = (s) => s.replace(/\s+/g, " ").slice(0, 90);
const count = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

/* One pass: jobs are [{ url, notes }]. outcome[url] collects the latest answer per note and how the connection went. */
async function runPass(title, jobs, outcome, delay) {
  log(`${C.b}${title}${C.x}`);
  const conn = { done: 0, connect: 0, timeout: 0, closed: 0 }, sends = { ok: 0, duplicate: 0, rejected: 0, timeout: 0, closed: 0 };
  const reasons = new Map(), bump = (k) => reasons.set(k, (reasons.get(k) || 0) + 1);
  const started = Date.now(); let finished = 0, running = 0, drawn = 0, lastLogged = 0;
  const draw = (final = false) => {
    const secs = (Date.now() - started) / 1000;
    const lines = [
      `   relays ${finished}/${jobs.length} done, ${running} in flight, ${(finished / Math.max(secs, 0.1)).toFixed(1)}/s, ${secs.toFixed(0)}s`,
      `   relays: ${C.g}reached ${conn.done + conn.closed}${C.x}  ${C.r}no connection ${conn.connect}  connect timed out ${conn.timeout}${C.x}`,
      `   notes sent: ${C.g}accepted ${sends.ok}  already had ${sends.duplicate}${C.x}  ${C.y}rejected ${sends.rejected}${C.x}  ${C.r}no OK ${sends.timeout}  cut off ${sends.closed}${C.x}`,
      ...[...reasons].sort((a, b) => b[1] - a[1]).slice(0, final ? 10 : 6).map(([k, n]) => `   ${C.d}${String(n).padStart(6)}  ${k}${C.x}`)];
    if (tty) { process.stderr.write((drawn ? `\x1b[${drawn}A` : "") + lines.map((l) => "\x1b[2K" + l).join("\n") + "\n"); drawn = lines.length; }
    else if (final) log(lines.join("\n"));
    else if (finished - lastLogged >= 100) { lastLogged = finished; log(lines.slice(0, 3).join("\n")); }
  };
  const timer = tty ? setInterval(draw, 200) : null;
  const savedDelay = opt.delay; opt.delay = delay;
  await pool(jobs, opt.concurrency, async ({ url, notes }) => {
    running++;
    const o = (outcome[url] ||= { notes: {} }); let n = 0;
    const r = await publish(url, notes, opt.timeout, (status, reason) => {
      const id = notes[n++].id; o.notes[id] = [status, reason]; sends[status]++;
      if (status !== "ok" && status !== "duplicate") bump("note " + reasonKey(status, reason));
    });
    o.conn = r.conn; o.reason = r.reason;
    running--; finished++; conn[r.conn]++;
    if (r.conn === "connect" || r.conn === "timeout") bump("relay " + reasonKey(r.conn, r.reason));
    if (!tty) draw();
  });
  opt.delay = savedDelay;
  if (timer) clearInterval(timer);
  draw(true);
}

async function main() {
  const now = Date.now(), stamp = new Date(now).toISOString();
  log(`${C.b}1. Finding notes${C.x}`);
  let notes;
  if (noteIds.length) notes = (await queryAll({ ids: noteIds })).filter(validId);
  else if (opt.days) notes = (await queryPaged({ kinds: [1], authors: [author], since: Math.floor(now / 1000) - opt.days * 86400 })).filter(validId);
  else {
    const n = opt.last || 1, wanted = (e) => opt.replies || !e.tags.some((t) => t[0] === "e");
    notes = (await queryPaged({ kinds: [1], authors: [author], limit: Math.max(20, n * 10) }, SEEDS, n > 1 ? 3 : 1)).filter(validId)
      .filter(wanted).sort((a, b) => b.created_at - a.created_at);
    notes = [...new Map(notes.map((e) => [e.id, e])).values()].slice(0, n);
  }
  notes = [...new Map(notes.map((e) => [e.id, e])).values()].sort((a, b) => a.created_at - b.created_at);
  if (!notes.length) { log(C.r + "No notes found on the seed relays." + C.x); process.exit(1); }
  const pk = notes[0].pubkey, byId = new Map(notes.map((e) => [e.id, e]));
  const replies = notes.filter((e) => e.tags.some((t) => t[0] === "e")).length;
  log(`   ${count(notes.length, "note")} (${replies} replies), ${new Date(notes[0].created_at * 1000).toLocaleString()} to ${new Date(notes.at(-1).created_at * 1000).toLocaleString()}`);
  for (const e of notes.slice(-5)) log(`   ${C.d}${e.id.slice(0, 12)}  ${short(e.content)}${C.x}`);
  if (notes.length > 5) log(`   ${C.d}… and ${notes.length - 5} older${C.x}`);
  const ownIds = notes.map((e) => e.id);

  if (opt.related) {
    log(`${C.b}1b. Finding reposts and mentions${C.x}`);
    const own = new Set(ownIds), links = new Map(ownIds.map((id) => [encodeNote(id), id]));
    const found = [...await queryAll({ kinds: [1, 6, 16], "#e": ownIds, limit: 1000 }), ...await queryAll({ kinds: [1], "#q": ownIds, limit: 1000 })];
    const mentioned = (e) => {
      if (e.tags.some((t) => t[0] === "q" && own.has(t[1]))) return true;
      if (e.tags.some((t) => t[0] === "e" && own.has(t[1]) && t[3] === "mention")) return true;
      for (const m of e.content.matchAll(/nostr:(note1[02-9ac-hj-np-z]+|nevent1[02-9ac-hj-np-z]+)/gi)) {
        if (links.has(m[1].toLowerCase())) return true;
        try { if (own.has(decodeId(m[1]))) return true; } catch {}
      }
      return false;
    };
    const related = new Map(); let reposts = 0, mentions = 0;
    for (const e of found) {
      if (!validId(e) || own.has(e.id) || related.has(e.id)) continue;
      if ((e.kind === 6 || e.kind === 16) && e.tags.some((t) => t[0] === "e" && own.has(t[1]))) { related.set(e.id, e); reposts++; }
      else if (e.kind === 1 && mentioned(e)) { related.set(e.id, e); mentions++; }
    }
    log(`   ${count(reposts, "repost")} and ${count(mentions, "mention")}, by ${count(new Set([...related.values()].map((e) => e.pubkey)).size, "author")}`);
    notes = [...notes, ...[...related.values()].sort((a, b) => a.created_at - b.created_at)];
  }
  const relatedIds = notes.slice(ownIds.length).map((e) => e.id);
  for (const e of notes) byId.set(e.id, e);

  log(`${C.b}2. Finding relays${C.x}`);
  const reg = loadRegistry(), known = Object.keys(reg.relays).length;
  let relays;
  if (opt.relays) {
    relays = [...new Set(readFileSync(opt.relays, "utf8").split(/\s+/).map(normalise).filter(Boolean))];
    log(`   ${relays.length} relays from ${opt.relays}`);
  } else {
    const lists = await queryPaged({ kinds: [10002], limit: opt.lists }, SEEDS, opt.listPages);
    const byAuthor = new Map(), named = new Map();
    for (const e of lists) if (e?.tags && (!byAuthor.has(e.pubkey) || byAuthor.get(e.pubkey).created_at < e.created_at)) byAuthor.set(e.pubkey, e);
    for (const e of byAuthor.values()) for (const u of new Set(e.tags.filter((t) => t[0] === "r").map((t) => normalise(t[1])).filter(Boolean))) named.set(u, (named.get(u) || 0) + 1);
    const own = byAuthor.get(pk) ?? (await queryAll({ kinds: [10002], authors: [pk], limit: 1 })).sort((a, b) => b.created_at - a.created_at)[0];
    const ownRelays = own ? own.tags.filter((t) => t[0] === "r").map((t) => normalise(t[1])).filter(Boolean) : [];
    const found = [...SEEDS, ...ownRelays, ...[...named].filter(([, n]) => n >= opt.minUsers).sort((a, b) => b[1] - a[1]).map(([u]) => u)];
    let added = 0;
    for (const u of found) { if (!reg.relays[u]) { reg.relays[u] = { found: stamp }; added++; } reg.relays[u].lastListed = stamp; }
    relays = Object.keys(reg.relays);
    log(`   ${byAuthor.size} relay lists read, ${found.length} relays listed by ${opt.minUsers}+ people or seeds or the author; ${added} new to the registry, which now has ${relays.length} (${opt.registry})`);
  }
  const skipped = new Map();
  relays = relays.filter((u) => { const why = skipReason(reg.relays[u], pk, now); if (why) skipped.set(u, why); return !why; });
  if (skipped.size) {
    const kinds = new Map(); for (const w of skipped.values()) { const k = w.split(":")[0]; kinds.set(k, (kinds.get(k) || 0) + 1); }
    log(`   skipping ${skipped.size}: ${[...kinds].map(([k, n]) => `${n} ${k}`).join(", ")} (--all tries them)`);
  }

  const outcome = {};
  await runPass(`3. Sending ${count(notes.length, "note")} to ${relays.length} relays`, relays.map((url) => ({ url, notes })), outcome, opt.delay);

  const waits = [30, 120, 300, 600];
  for (let pass = 0; pass < opt.retries; pass++) {
    const jobs = [];
    for (const [url, o] of Object.entries(outcome)) {
      if (o.conn === "connect" || o.conn === "timeout") { if (connCanMend(o.conn, o.reason)) jobs.push({ url, notes }); continue; }
      const again = notes.filter((e) => { const a = o.notes[e.id]; return !a || sendCanMend(a[0], a[1]); });
      if (again.length) jobs.push({ url, notes: again });
    }
    if (!jobs.length) break;
    const wait = waits[pass] ?? 600;
    log(`${C.d}   ${count(jobs.length, "relay")} to try again in ${wait}s${C.x}`);
    await new Promise((r) => setTimeout(r, wait * 1000));
    await runPass(`3.${pass + 1} Retrying ${jobs.length} relays`, jobs, outcome, Math.max(opt.delay, 1000));
  }

  // claimed: the relay said OK or duplicate
  const claimed = new Map(notes.map((e) => [e.id, new Set()]));
  for (const [url, o] of Object.entries(outcome)) for (const [id, [status]] of Object.entries(o.notes)) if (status === "ok" || status === "duplicate") claimed.get(id).add(url);

  let verified = null;
  if (opt.verify) {
    const reached = Object.entries(outcome).filter(([, o]) => o.conn === "done" || o.conn === "closed").map(([u]) => u);
    log(`${C.b}4. Checking: asking ${reached.length} reached relays for the notes${C.x}`);
    verified = new Map(notes.map((e) => [e.id, new Set()]));
    let done = 0, hits = 0;
    const ids = notes.map((e) => e.id);
    /* Ask in chunks of 50 ids: some relays cap a filter's ids or its result count. A relay that has just taken many
    notes often refuses or drops reads for a while, so one that claimed notes but sent none back is asked again after
    a minute. */
    const ask = async (url) => {
      let n = 0;
      for (let k = 0; k < ids.length; k += 50) {
        const chunk = ids.slice(k, k + 50);
        for (const e of await query(url, { ids: chunk, limit: chunk.length }, opt.timeout + 5))
          if (e && byId.has(e.id) && validId(e) && !verified.get(e.id).has(url)) { verified.get(e.id).add(url); hits++; n++; }
      }
      outcome[url].verified = (outcome[url].verified || 0) + n;
      done++;
      if (tty) process.stderr.write(`\r\x1b[2K   ${done} asked, ${hits} copies found`);
    };
    await pool(reached, opt.concurrency, ask);
    if (tty) process.stderr.write("\n");
    const again = reached.filter((u) => !outcome[u].verified && Object.values(outcome[u].notes).some(([s]) => s === "ok" || s === "duplicate"));
    if (again.length) {
      log(`${C.d}   ${count(again.length, "relay")} said they hold notes but sent none back; asking again in 60s${C.x}`);
      await new Promise((r) => setTimeout(r, 60000));
      await pool(again, opt.concurrency, ask);
      if (tty) process.stderr.write("\n");
    }
  }

  // ---- update the registry
  for (const [url, o] of Object.entries(outcome)) {
    const e = (reg.relays[url] ||= { found: stamp }); e.lastTried = stamp;
    const answers = Object.values(o.notes);
    const held = (o.verified || 0) > 0 || answers.some(([s]) => s === "ok" || s === "duplicate");
    if (held) { e.lastOk = stamp; e.deadCount = 0; delete e.deadReason; if (e.refused) delete e.refused[pk]; }
    else if ((o.conn === "connect" || o.conn === "timeout") && DEAD.test(o.reason || "")) { e.deadCount = (e.deadCount || 0) + 1; e.deadReason = o.reason; }
    else if (answers.length && answers.every(([s, r]) => s === "rejected" && FOR_GOOD.test(r))) {
      e.refused ||= {}; const was = e.refused[pk];
      e.refused[pk] = { reason: answers[0][1].slice(0, 120), count: (was?.count || 0) + 1, at: stamp };
    } else if (o.conn === "done" || o.conn === "closed") e.deadCount = 0;
  }
  if (!opt.relays) saveRegistry(reg);

  if (opt.out) {
    writeFileSync(opt.out, JSON.stringify({ notes: notes.map((e) => e.id), at: stamp, skipped: Object.fromEntries(skipped),
      results: Object.entries(outcome).map(([url, o]) => ({ url, ...o })) }, null, 1));
    log(`   results written to ${opt.out}`);
  }

  const spread = (m) => { const h = [...m.values()].map((s) => s.size).sort((a, b) => a - b); return { min: h[0], max: h.at(-1), median: h[h.length >> 1] }; };
  if (relatedIds.length) {
    const pick = (m, ids) => new Map(ids.map((id) => [id, m.get(id)]));
    const rc = spread(pick(claimed, relatedIds)), rv = verified && spread(pick(verified, relatedIds));
    log(`${C.b}${relatedIds.length} reposts and mentions, per event: ${rc.min}–${rc.max} relays said they hold it (median ${rc.median})` +
      (rv ? `; ${rv.min}–${rv.max} sent it back (median ${rv.median})` : "") + C.x);
    for (const m of [claimed, verified]) if (m) for (const id of relatedIds) m.delete(id);
    notes = notes.slice(0, ownIds.length);
  }
  const c = spread(claimed), v = verified && spread(verified);
  if (notes.length === 1) {
    log(`${C.b}Note ${notes[0].id.slice(0, 12)}…: ${c.max} relays said they hold it${v ? `, ${v.max} sent it back when asked` : ""} (of ${relays.length} tried)${C.x}`);
  } else {
    log(`${C.b}${notes.length} notes, per note: ${c.min}–${c.max} relays said they hold it (median ${c.median})` +
      (v ? `; ${v.min}–${v.max} sent it back when asked (median ${v.median})` : "") + ` (of ${relays.length} tried)${C.x}`);
  }
  process.exit(0);
}
main().catch((e) => { log(C.r + e.stack + C.x); process.exit(1); });
