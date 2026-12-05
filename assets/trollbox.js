/* The trollbox: a chat in a box in the corner, on nostr, on screens wide and tall enough for it.

Every message is a reply to one note (NOTE, by AUTHOR): kind 1, with an `e` tag naming the note as its root and a `p` tag naming its author, so the
whole conversation can also be read, and answered, under that note in any nostr client. The box asks a few public relays for the replies and keeps
the subscription open for new ones; the note itself is not shown, only what answers it. A name given in the box is published as the key's profile (kind 0, NIP-01),
and the names of those who write are read from theirs.

Writing needs a key: one is made in this browser the first time something is sent, kept in its own storage, and used for nothing else (not the
visit count's key). Nothing is sent until someone writes. Messages are text and shown as text, 280 characters at most, one every 15 seconds.

    ?troll=off     no box
    ?troll=on      on this machine (127.0.0.1), writing too: otherwise a page opened here reads but sends nothing
    ?relay=URL     on this machine only: that relay in place of the public ones (to try it against fake_relay.mjs)
    ?note=ID&author=KEY   on this machine only: replies to that note instead (hex)

Signing is visit.js's BIP-340; what the relays send is checked to hash to its id, and to be a reply to the note.
*/
(() => {
  "use strict";
  // the note everything replies to: its id and its author (hex). Empty, and there is no box.
  const SITE_NOTE = "124a8ee437908e843115681ad62d8c8dc701b3ad4a10e59cffe3da1d438d969d";     // note1zf9gaephjz8ggvg4dqddvtvv3hrsrvadfggwt88lu0dp6sudj6wsrczjet
  const SITE_AUTHOR = "d91191e30e00444b942c0e82cad470b32af171764c2275bee0bd99377efd4075";
  const RELAYS = ["wss://nos.lol", "wss://relay.primal.net", "wss://nostr.mom", "wss://relay.snort.social", "wss://offchain.pub",
                  "wss://nostr.bitcoiner.social", "wss://nostr.data.haus"];
  const STORE = "pubkey-health.troll", OPEN = "pubkey-health.troll-open";
  const MAX = 280, EVERY = 15000, KEEP = 300, WIDE = "(min-width: 1280px) and (min-height: 640px)";
  const N = 0xfffffffffffffffffffffffffffffffebaaedce6af48a03bbfd25e8cd0364141n;

  const query = new URLSearchParams(location.search);
  const here = ["127.0.0.1", "localhost", "[::1]"].includes(location.hostname);
  const tried = here && /^[0-9a-f]{64}$/.test(query.get("note") || "");      // on this machine: another note, to try it
  const NOTE = tried ? query.get("note") : SITE_NOTE, AUTHOR = tried ? query.get("author") || "" : SITE_AUTHOR;
  if (!NOTE || query.get("troll") === "off" || !window.WebSocket || !window.crypto?.subtle) return;
  const relayList = here && query.get("relay") ? [query.get("relay")] : RELAYS;
  const canWrite = !here || query.get("troll") === "on" || !!query.get("relay");

  const hex = (bytes) => Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  const digest = async (text) => hex(new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text))));
  const serial = (e) => JSON.stringify([0, e.pubkey, e.created_at, e.kind, e.tags, e.content]);
  const el = (tag, cls, text) => { const n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; };

  let started = false;
  const wide = window.matchMedia(WIDE);
  const go = () => { if (!started && wide.matches) { started = true; start(); } };
  wide.addEventListener?.("change", go);
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", go); else go();

  function start() {
    const host = document.querySelector(".sc") || document.body;
    const box = el("aside", "troll");
    box.setAttribute("aria-label", "Trollbox");
    const head = el("button", "troll-head");
    head.type = "button";
    const title = el("span", null, "[ TROLLBOX ]"), count = el("small", null, "");
    head.append(title, count);
    const body = el("div", "troll-body");
    const log = el("ol", "troll-log");
    log.setAttribute("role", "log");
    const state = el("p", "troll-state", "connecting…");
    const form = el("form", "troll-form");
    const name = el("input", "troll-name");
    Object.assign(name, { type: "text", maxLength: 24, placeholder: "name", autocomplete: "off", spellcheck: false });
    name.setAttribute("aria-label", "Your name");
    const text = el("input", "troll-text");
    Object.assign(text, { type: "text", maxLength: MAX, placeholder: canWrite ? "say something" : "reading only, on this machine", autocomplete: "off" });
    text.setAttribute("aria-label", "Message");
    text.disabled = !canWrite;
    const sendButton = el("button", "troll-send", "↵");
    Object.assign(sendButton, { type: "submit", title: "Send (Enter)", disabled: !canWrite });
    sendButton.setAttribute("aria-label", "Send");
    form.append(name, text, sendButton);                 // a form of two fields sends on Enter only if it has a submit button
    body.append(log, state, form);
    box.append(head, body);
    host.appendChild(box);

    let open = true;
    try { open = localStorage.getItem(OPEN) !== "0"; } catch { /* kept nowhere: open */ }
    const show = () => { box.classList.toggle("shut", !open); head.setAttribute("aria-expanded", String(open)); if (open) log.scrollTop = log.scrollHeight; };
    head.addEventListener("click", () => { open = !open; if (open) unseen = 0; try { localStorage.setItem(OPEN, open ? "1" : "0"); } catch {} show(); });
    show();

    // what is kept: messages by id, names by key, this browser's key and name
    const messages = new Map(), names = new Map(), asked = new Set();
    let me = null, lastSent = 0, unseen = 0;
    const loadedAt = Math.floor(Date.now() / 1000);
    try { me = JSON.parse(localStorage.getItem(STORE) || "null"); } catch { me = null; }
    if (me && !/^[0-9a-f]{64}$/.test(me.key || "")) me = null;
    if (me?.name) name.value = me.name;

    const who = (pubkey) => names.get(pubkey) || pubkey.slice(0, 8);
    const clock = (at) => new Date(at * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    function render() {
      const atEnd = log.scrollHeight - log.scrollTop - log.clientHeight < 30;
      log.textContent = "";
      const shown = [...messages.values()].sort((a, b) => a.created_at - b.created_at).slice(-KEEP);
      for (const m of shown) {
        const li = el("li", me && m.pubkey === me.pub ? "mine" : "");
        li.title = new Date(m.created_at * 1000).toLocaleString();
        li.append(el("time", null, clock(m.created_at)), el("b", null, who(m.pubkey)), el("span", null, m.content));
        log.appendChild(li);
      }
      count.textContent = messages.size ? ` ${messages.size}` + (!open && unseen ? ` · ${unseen} new` : "") : "";
      if (atEnd || !open) log.scrollTop = log.scrollHeight;
    }

    // relays: asked once for the replies and the note, kept open for new replies; names asked for as keys turn up
    const relays = relayList.map((url) => ({ url, socket: null, up: false, fails: 0 }));
    const send = (msg) => { for (const r of relays) if (r.up) try { r.socket.send(JSON.stringify(msg)); } catch {} };
    function connect(r) {
      if (r.socket || r.fails >= 3) return;
      let socket;
      try { socket = new WebSocket(r.url); } catch { r.fails++; return; }
      r.socket = socket;
      socket.onopen = () => {
        r.up = true;
        socket.send(JSON.stringify(["REQ", "troll", { kinds: [1], "#e": [NOTE], limit: KEEP }]));
        if (names.size || asked.size) socket.send(JSON.stringify(["REQ", "names", { kinds: [0], authors: [...asked] }]));
        status();
      };
      socket.onmessage = (m) => { try { const [word, , e] = JSON.parse(m.data); if (word === "EVENT") take(e); } catch {} };
      socket.onclose = () => { r.socket = null; if (!r.up) r.fails++; r.up = false; status(); setTimeout(() => connect(r), 20000 * (r.fails + 1)); };
    }
    function status(note) {
      const up = relays.filter((r) => r.up).length;
      state.textContent = note || (up ? `on ${up} nostr relay${up === 1 ? "" : "s"} · replies to the site's note` : "no relay yet…");
    }
    let nameTimer = null;
    function wantName(pubkey) {
      if (asked.has(pubkey)) return;
      asked.add(pubkey);
      clearTimeout(nameTimer);
      nameTimer = setTimeout(() => send(["REQ", "names", { kinds: [0], authors: [...asked] }]), 800);
    }
    const seen = new Set();
    async function take(e) {
      if (!e || typeof e.id !== "string" || seen.has(e.id) || typeof e.content !== "string" || !Array.isArray(e.tags)) return;
      seen.add(e.id);
      try { if ((await digest(serial(e))) !== e.id) return; } catch { return; }
      if (e.kind === 0) {
        let profile = {};
        try { profile = JSON.parse(e.content) || {}; } catch {}
        const nick = String(profile.name || profile.display_name || "").trim().slice(0, 24);
        const had = names.get(`@${e.pubkey}`) || 0;
        if (nick && e.created_at >= had) { names.set(e.pubkey, nick); names.set(`@${e.pubkey}`, e.created_at); render(); }
        return;
      }
      if (e.kind !== 1) return;
      if (e.id === NOTE || !e.tags.some((t) => t[0] === "e" && t[1] === NOTE)) return;
      messages.set(e.id, { id: e.id, pubkey: e.pubkey, created_at: e.created_at, content: e.content.slice(0, 1000) });
      if (!open && e.created_at > loadedAt) unseen++;
      wantName(e.pubkey);
      render();
    }

    // writing
    async function sign(kind, tags, content) {
      const signer = window.dormantVisit;
      if (!signer) throw new Error("no signing");
      if (!me) {
        let d = 0n;
        while (!(d > 0n && d < N)) d = BigInt("0x" + hex(crypto.getRandomValues(new Uint8Array(32))));
        me = { key: d.toString(16).padStart(64, "0"), name: "" };
      }
      const d = BigInt("0x" + me.key);
      me.pub = me.pub || signer.xonly(d);
      const e = { pubkey: me.pub, created_at: Math.floor(Date.now() / 1000), kind, tags, content };
      e.id = await digest(serial(e));
      e.sig = hex(await signer.sign(Uint8Array.from(e.id.match(/../g), (b) => parseInt(b, 16)), d, crypto.getRandomValues(new Uint8Array(32))));
      try { localStorage.setItem(STORE, JSON.stringify(me)); } catch {}
      return e;
    }
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const said = text.value.trim().slice(0, MAX);
      if (!said || !canWrite) return;
      const wait = lastSent + EVERY - Date.now();
      if (wait > 0) return status(`one message every ${EVERY / 1000} s: ${Math.ceil(wait / 1000)} s to wait`);
      if (!relays.some((r) => r.up)) return status("no relay to send to yet");
      lastSent = Date.now();
      text.value = "";
      try {
        const nick = name.value.trim().slice(0, 24);
        if (nick && (!me || nick !== me.name)) {        // a new name: published as this key's profile first
          const profile = await sign(0, [], JSON.stringify({ name: nick }));
          me.name = nick;
          try { localStorage.setItem(STORE, JSON.stringify(me)); } catch {}
          send(["EVENT", profile]);
          take(profile);
        }
        const e = await sign(1, [["e", NOTE, "", "root"], ...(AUTHOR ? [["p", AUTHOR]] : [])], said);
        send(["EVENT", e]);
        take(e);
        status();
      } catch (error) { status(`not sent: ${error.message || error}`); }
    });
    text.addEventListener("focus", () => { unseen = 0; render(); });

    relays.forEach(connect);
    render();
    addEventListener("pagehide", () => relays.forEach((r) => { if (r.socket) { r.socket.onclose = null; try { r.socket.close(); } catch {} } }));
  }
})();
