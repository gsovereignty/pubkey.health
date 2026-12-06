/* A count of visitors, on nostr: one signed event per browser per day, sent to a few public relays.

Each browser gets a key of its own the first time it opens the site, made here and kept in its own storage (localStorage, with a copy in IndexedDB,
and the browser asked to keep both), so that the same browser comes back as the same key and is not counted twice. Once a day (UTC) the page signs
an event with that key and sends it to ten public relays, each connected to, published to and disconnected from: kind 30078 (application data,
NIP-78), with a `t` tag to subscribe to, a `d` tag naming the day, so that a relay keeps one event per browser per day however often it is sent,
and `e` and `p` tags answering the site's note (nevent1qvzqqqqqqypzpkg3…), so that the visits can also be found by that note. Nothing about the
visitor is in it: no address, no page, no words. The key is used for nothing else.

To see the visits: subscribe on any of the relays to {"kinds":[30078],"#t":["pubkey-health-visit"]} or {"kinds":[30078],"#e":[the note's id]};
each distinct pubkey is a browser, each event a day it came. Opened on this machine (127.0.0.1, localhost) the page sends nothing unless asked to
with ?count=on, and ?count=off stops it anywhere.

The signing is BIP-340 Schnorr over secp256k1, written out below, with SHA-256 from the browser's own crypto.subtle: nothing is loaded for it.
*/
(() => {
  "use strict";
  const RELAYS = ["wss://nos.lol", "wss://relay.primal.net", "wss://nostr.mom", "wss://relay.snort.social", "wss://offchain.pub",
                  "wss://relay.nostr.net", "wss://nostr.bitcoiner.social", "wss://relay.coinos.io", "wss://relay.fountain.fm", "wss://nostr.data.haus"];
  // the note every visit answers (nevent1qvzqqqqqqypzpkg3…): its id and its author
  const NOTE = "beab8760e0c26e74e616f13513d05563c1a8013f2786650228579005f7e59768";
  const AUTHOR = "d91191e30e00444b942c0e82cad470b32af171764c2275bee0bd99377efd4075";
  const KIND = 30078, TAG = "pubkey-health-visit", PREFIX = "pubkey.health:visit:";
  const STORE = "dormant-coins.visit", WAIT = 10000;    // the key and the last day sent; how long to wait for a relay

  // secp256k1 and BIP-340
  const P = 2n ** 256n - 2n ** 32n - 977n;
  const N = 0xfffffffffffffffffffffffffffffffebaaedce6af48a03bbfd25e8cd0364141n;
  const G = [0x79be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798n, 0x483ada7726a3c4655da4fbfc0e1108a8fd17b448a68554199c47d08ffb10d4b8n];
  const mod = (a, m = P) => ((a % m) + m) % m;
  function inv(a, m = P) {                 // the inverse of a mod m, by the extended Euclid
    let [x, y, u, v] = [mod(a, m), m, 1n, 0n];
    while (x) { const q = y / x; [x, y, u, v] = [y - q * x, x, v - q * u, u]; }
    return mod(v, m);
  }
  function add(a, b) {                     // points in affine form, null the point at infinity
    if (!a) return b;
    if (!b) return a;
    if (a[0] === b[0] && mod(a[1] + b[1]) === 0n) return null;
    const l = a[0] === b[0] ? mod(3n * a[0] * a[0] * inv(2n * a[1])) : mod((b[1] - a[1]) * inv(b[0] - a[0]));
    const x = mod(l * l - a[0] - b[0]);
    return [x, mod(l * (a[0] - x) - a[1])];
  }
  function mul(k, point = G) {
    let r = null;
    for (let q = point; k > 0n; k >>= 1n, q = add(q, q)) if (k & 1n) r = add(r, q);
    return r;
  }
  const hex = (bytes) => Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  const bytes = (h) => Uint8Array.from(h.match(/../g), (b) => parseInt(b, 16));
  const num = (b) => BigInt("0x" + hex(b));
  const b32 = (n) => bytes(n.toString(16).padStart(64, "0"));
  const join = (...parts) => { const out = new Uint8Array(parts.reduce((s, p) => s + p.length, 0)); let at = 0; for (const p of parts) { out.set(p, at); at += p.length; } return out; };
  const sha256 = async (b) => new Uint8Array(await crypto.subtle.digest("SHA-256", b));
  async function tagged(tag, ...parts) {
    const t = await sha256(new TextEncoder().encode(tag));
    return sha256(join(t, t, ...parts));
  }
  const xonly = (d) => hex(b32(mul(d)[0]));

  async function sign(message, d0, aux) {  // BIP-340: the 64-byte signature of a 32-byte message under secret key d0
    const point = mul(d0);
    const d = point[1] % 2n === 0n ? d0 : N - d0;
    const masked = b32(d ^ num(await tagged("BIP0340/aux", aux)));
    const k0 = mod(num(await tagged("BIP0340/nonce", masked, b32(point[0]), message)), N);
    if (k0 === 0n) throw new Error("nonce is zero");
    const r = mul(k0);
    const k = r[1] % 2n === 0n ? k0 : N - k0;
    const e = mod(num(await tagged("BIP0340/challenge", b32(r[0]), b32(point[0]), message)), N);
    return join(b32(r[0]), b32(mod(k + e * d, N)));
  }

  async function verify(pubkey, message, sig) {   // BIP-340: whether sig (64 bytes) signs message (32 bytes) under pubkey (32 bytes, x only)
    const x = num(pubkey);
    if (x >= P) return false;
    const y2 = mod(x ** 3n + 7n);
    let y = 1n;
    for (let b = y2, e = (P + 1n) / 4n; e > 0n; e >>= 1n, b = mod(b * b)) if (e & 1n) y = mod(y * b);
    if (mod(y * y) !== y2) return false;
    const r = num(sig.subarray(0, 32)), s = num(sig.subarray(32));
    if (r >= P || s >= N) return false;
    const e = mod(num(await tagged("BIP0340/challenge", sig.subarray(0, 32), pubkey, message)), N);
    const R = add(mul(s), mul(N - e, [x, y % 2n === 0n ? y : P - y]));
    return !!R && R[1] % 2n === 0n && R[0] === r;
  }

  // the key: kept in localStorage and in IndexedDB, each restoring the other
  function fresh() {
    for (;;) {
      const d = num(crypto.getRandomValues(new Uint8Array(32)));
      if (d > 0n && d < N) return { key: d.toString(16).padStart(64, "0"), sent: "" };
    }
  }
  const valid = (s) => s && /^[0-9a-f]{64}$/.test(s.key) && BigInt("0x" + s.key) > 0n && BigInt("0x" + s.key) < N;
  function local(write) {
    try {
      if (write) localStorage.setItem(STORE, JSON.stringify(write));
      else return JSON.parse(localStorage.getItem(STORE) || "null");
    } catch (_) { return null; }
  }
  function idb(write) {
    return new Promise((done) => {
      try {
        const open = indexedDB.open(STORE, 1);
        open.onupgradeneeded = () => open.result.createObjectStore("kv");
        open.onerror = () => done(null);
        open.onsuccess = () => {
          const db = open.result, tx = db.transaction("kv", write ? "readwrite" : "readonly"), kv = tx.objectStore("kv");
          const req = write ? kv.put(write, "visit") : kv.get("visit");
          req.onsuccess = () => done(write ? write : req.result || null);
          req.onerror = () => done(null);
          tx.oncomplete = () => db.close();
        };
      } catch (_) { done(null); }
    });
  }
  async function keep(state) { local(state); await idb(state); }

  function send(event) {                   // to each relay at once: connect, publish, disconnect; true if any of them took it
    return Promise.all(RELAYS.map((url) => new Promise((done) => {
      let socket;
      const finish = (ok) => { try { socket.close(); } catch (_) {} done(ok); };
      const timer = setTimeout(() => finish(false), WAIT);
      try {
        socket = new WebSocket(url);
        socket.onopen = () => socket.send(JSON.stringify(["EVENT", event]));
        socket.onmessage = (m) => {
          try {
            const [word, id, ok] = JSON.parse(m.data);
            if (word === "OK" && id === event.id) { clearTimeout(timer); finish(ok === true); }
          } catch (_) {}
        };
        socket.onerror = () => { clearTimeout(timer); finish(false); };
      } catch (_) { clearTimeout(timer); finish(false); }
    }))).then((answers) => { window.dormantVisit.last = RELAYS.map((url, i) => [url, answers[i]]); return answers.some(Boolean); });
  }

  async function visit() {
    const asked = new URLSearchParams(location.search).get("count");
    const here = ["127.0.0.1", "localhost", "[::1]"].includes(location.hostname);
    if (asked === "off" || (here && asked !== "on") || !window.crypto?.subtle || !window.WebSocket) return;
    let state = local();
    if (!valid(state)) state = await idb();
    if (!valid(state)) state = fresh();
    await keep(state);                     // written back to both, so that either one restores the other
    try { await navigator.storage?.persist?.(); } catch (_) {}
    const day = new Date().toISOString().slice(0, 10);
    if (state.sent === day) return;        // this browser is counted for today already
    const d = BigInt("0x" + state.key), pubkey = xonly(d), created_at = Math.floor(Date.now() / 1000);
    const tags = [["d", PREFIX + day], ["t", TAG], ["e", NOTE, "", "root"], ["p", AUTHOR]], content = "";
    const id = hex(await sha256(new TextEncoder().encode(JSON.stringify([0, pubkey, created_at, KIND, tags, content]))));
    const sig = hex(await sign(bytes(id), d, crypto.getRandomValues(new Uint8Array(32))));
    if (await send({ id, pubkey, created_at, kind: KIND, tags, content, sig })) await keep({ key: state.key, sent: day });
  }

  window.dormantVisit = { sign, xonly, verify };   // for checking the signing against BIP-340's own test vectors
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", () => setTimeout(visit, 1500));
  else setTimeout(visit, 1500);
})();
