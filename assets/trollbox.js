/* The trollbox: a chat in a box in the corner, on nostr, on screens wide and tall enough for it; on smaller ones a TROLLBOX button among the
page's buttons at the top, with the number of messages on it, opens it over the whole screen.

Every message is a reply to one note (NOTE, by AUTHOR): kind 1, with an `e` tag naming the note as its root and a `p` tag naming its author, so the
whole conversation can also be read, and answered, under that note in any nostr client. The box asks a few public relays for the replies and keeps
the subscription open for new ones; the note itself is not shown, only what answers it. A name given in the box is published as the key's profile (kind 0, NIP-01),
and the names of those who write are read from theirs.

Writing needs a key: one is made in this browser the first time something is sent, kept in its own storage, and used for nothing else (not the
visit count's key). Nothing is sent until someone writes. Messages are text and shown as text, 280 characters at most, one every 15 seconds.

Threads (NIP-10): ↩ on a message answers it, adding an `e` tag marked "reply" naming it and a `p` tag naming its writer; the note stays the root.
A message is shown under the one its "reply" tag names (or, from clients that mark nothing, its last unmarked `e` tag), if the box has it; otherwise
at the top level. Threads are ordered by their latest message, so the busiest sit at the bottom; replies within one by time, indented to four deep.

    ?troll=off     no box
    ?troll=on      on this machine (127.0.0.1), writing too: otherwise a page opened here reads but sends nothing
    ?relay=URL     on this machine only: that relay in place of the public ones (to try it against fake_relay.mjs)
    ?note=ID&author=KEY   on this machine only: replies to that note instead (hex)

A link in the head opens the thread on Primal (primal.net/e/note1…).
Messages with a word in SPAM (airdrop, solana: any case, any part of a word) are not shown.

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
  const SPAM = /airdrop|solana/i;      // a message with any of these in it, in any case, is not shown (spam)
  const MAX = 280, EVERY = 15000, KEEP = 300, WIDE = "(min-width: 1280px) and (min-height: 640px)";
  const N = 0xfffffffffffffffffffffffffffffffebaaedce6af48a03bbfd25e8cd0364141n;

  const query = new URLSearchParams(location.search);
  const here = ["127.0.0.1", "localhost", "[::1]"].includes(location.hostname);
  const tried = here && /^[0-9a-f]{64}$/.test(query.get("note") || "");      // on this machine: another note, to try it
  const NOTE = tried ? query.get("note") : SITE_NOTE, AUTHOR = tried ? query.get("author") || "" : SITE_AUTHOR;
  if (!NOTE || query.get("troll") === "off" || !window.WebSocket || !window.crypto?.subtle) return;
  const relayList = here && query.get("relay") ? [query.get("relay")] : RELAYS;
  const canWrite = !here || query.get("troll") === "on" || !!query.get("relay");

  // NIP-19: the note's id as note1…, for the link that opens the thread on Primal
  function note1(idHex) {
    const CHARS = "qpzry9x8gf2tvdw0s3jn54khce6mua7l", G = [0x3b6a57b2, 0x26508e6d, 0x1ea119fa, 0x3d4233dd, 0x2a1462b3];
    const words = [];
    let acc = 0, bits = 0;
    for (const byte of idHex.match(/../g).map((b) => parseInt(b, 16))) { acc = (acc << 8) | byte; bits += 8; while (bits >= 5) { bits -= 5; words.push((acc >> bits) & 31); } acc &= (1 << bits) - 1; }
    if (bits) words.push((acc << (5 - bits)) & 31);
    const polymod = (values) => { let chk = 1; for (const v of values) { const top = chk >> 25; chk = ((chk & 0x1ffffff) << 5) ^ v; for (let i = 0; i < 5; i++) if ((top >> i) & 1) chk ^= G[i]; } return chk; };
    const hrp = "note", expanded = [...[...hrp].map((c) => c.charCodeAt(0) >> 5), 0, ...[...hrp].map((c) => c.charCodeAt(0) & 31)];
    const mod = polymod([...expanded, ...words, 0, 0, 0, 0, 0, 0]) ^ 1;
    const check = [0, 1, 2, 3, 4, 5].map((i) => (mod >> (5 * (5 - i))) & 31);
    return hrp + "1" + [...words, ...check].map((w) => CHARS[w]).join("");
  }
  const hex = (bytes) => Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  const digest = async (text) => hex(new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text))));
  const serial = (e) => JSON.stringify([0, e.pubkey, e.created_at, e.kind, e.tags, e.content]);
  const el = (tag, cls, text) => { const n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; };

  let started = false;
  const wide = window.matchMedia(WIDE);
  const slot = () => document.querySelector(".shell.top .right");   // where the button goes on a smaller screen: pages without it have no box there
  const go = () => { if (!started && (wide.matches || slot())) { started = true; start(); } };
  wide.addEventListener?.("change", go);
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", go); else go();

  function start() {
    const host = document.querySelector(".sc") || document.body;
    const box = el("aside", "troll");
    box.setAttribute("aria-label", "Trollbox");
    const head = el("button", "troll-head");
    head.type = "button";
    const title = el("span", null, "TROLLBOX"), count = el("small", null, "");
    head.append(title, count);
    const top = el("div", "troll-top");                 // the head, the link to the thread on Primal, and (over the whole screen) ✕
    const primal = el("a", "troll-out");
    Object.assign(primal, { href: `https://primal.net/e/${note1(NOTE)}`, target: "_blank", rel: "noopener noreferrer", title: "Open this thread on Primal" });
    primal.setAttribute("aria-label", "Open this thread on Primal (new tab)");
    primal.innerHTML = 'primal <svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="square">'
      + '<path d="M9 2.5h4.5V7M13.5 2.5 7 9M11.5 9.5v4h-9v-9h4"/></svg>';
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
    const replying = el("div", "troll-reply");          // "↩ replying to …  ✕", above the form while answering one message
    const replyingTo = el("span"), cancel = el("button", "troll-cancel", "✕");
    Object.assign(cancel, { type: "button", title: "Not a reply (Esc)" });
    cancel.setAttribute("aria-label", "Cancel reply");
    replying.append(replyingTo, cancel);
    replying.hidden = true;
    body.append(log, state, replying, form);
    const shut = el("button", "troll-x", "✕");           // shown only over the whole screen: closes it, as the head does there
    Object.assign(shut, { type: "button", title: "Close (Esc)" });
    shut.setAttribute("aria-label", "Close the trollbox");
    top.append(head, primal, shut);
    box.append(top, body);
    host.appendChild(box);

    // on a smaller screen: a button at the top, the number of messages on it, opening the box over the whole screen
    const button = el("button", "troll-btn");
    button.type = "button";
    const badge = el("span", "troll-badge", "");
    badge.hidden = true;
    button.append(el("span", null, "TROLLBOX"), badge);
    button.setAttribute("aria-haspopup", "dialog");
    slot()?.appendChild(button);

    let open = true, up = false;                        // open: the corner box unfolded (wide screens); up: the box over the whole screen (others)
    try { open = localStorage.getItem(OPEN) !== "0"; } catch { /* kept nowhere: open */ }
    const looking = () => (wide.matches ? open : up);
    const show = () => {
      box.classList.toggle("shut", !open);
      box.classList.toggle("up", up && !wide.matches);
      document.documentElement.classList.toggle("troll-lock", up && !wide.matches);
      head.setAttribute("aria-expanded", String(wide.matches ? open : up));
      button.setAttribute("aria-expanded", String(up));
      if (looking()) { unseen = 0; log.scrollTop = log.scrollHeight; }
      if (typeof render === "function" && messages) render();
    };
    const lift = (on) => { up = on; show(); if (!on) button.focus(); };
    button.addEventListener("click", () => lift(true));
    shut.addEventListener("click", () => lift(false));
    head.addEventListener("click", () => {
      if (!wide.matches) return lift(false);
      open = !open;
      try { localStorage.setItem(OPEN, open ? "1" : "0"); } catch {}
      show();
    });
    document.addEventListener("keydown", (event) => { if (event.key === "Escape" && up && !replyTo) lift(false); });
    wide.addEventListener?.("change", () => { if (wide.matches && up) up = false; show(); });
    show();

    // what is kept: messages by id, names by key, this browser's key and name
    var messages = new Map(), names = new Map(), asked = new Set(), unseen = 0;
    let me = null, lastSent = 0, replyTo = null;
    const loadedAt = Math.floor(Date.now() / 1000);
    try { me = JSON.parse(localStorage.getItem(STORE) || "null"); } catch { me = null; }
    if (me && !/^[0-9a-f]{64}$/.test(me.key || "")) me = null;
    if (me?.name) name.value = me.name;

    const who = (pubkey) => names.get(pubkey) || pubkey.slice(0, 8);
    const clock = (at) => new Date(at * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    // threads: each message under its parent if the box has it, else at the top; threads by latest activity, replies by time
    function threads() {
      const kids = new Map(), top = [];
      for (const m of messages.values()) {
        if (m.parent && m.parent !== m.id && messages.has(m.parent)) {
          if (!kids.has(m.parent)) kids.set(m.parent, []);
          kids.get(m.parent).push(m);
        } else top.push(m);
      }
      const latest = new Map(), seenAt = new Set();
      const last = (m) => {
        if (latest.has(m.id)) return latest.get(m.id);
        if (seenAt.has(m.id)) return m.created_at;     // no loops, whatever the tags say
        seenAt.add(m.id);
        let at = m.created_at;
        for (const k of kids.get(m.id) || []) at = Math.max(at, last(k));
        latest.set(m.id, at);
        return at;
      };
      for (const list of kids.values()) list.sort((a, b) => a.created_at - b.created_at);
      top.sort((a, b) => last(a) - last(b) || a.created_at - b.created_at);
      const out = [], placed = new Set();
      const walk = (m, depth) => {
        if (placed.has(m.id)) return;
        placed.add(m.id);
        out.push([m, depth]);
        for (const k of kids.get(m.id) || []) walk(k, depth + 1);
      };
      for (const m of top) walk(m, 0);
      return out.slice(-KEEP);
    }
    function render() {
      const atEnd = log.scrollHeight - log.scrollTop - log.clientHeight < 30;
      log.textContent = "";
      for (const [m, depth] of threads()) {
        const li = el("li", [me && m.pubkey === me.pub ? "mine" : "", depth ? "sub" : "", replyTo?.id === m.id ? "target" : ""].filter(Boolean).join(" "));
        li.style.setProperty("--d", Math.min(depth, 4));
        li.title = new Date(m.created_at * 1000).toLocaleString();
        li.append(el("time", null, clock(m.created_at)), el("b", null, who(m.pubkey)), el("span", null, m.content));
        if (canWrite) {
          const answer = el("button", "troll-re", "↩");
          Object.assign(answer, { type: "button", title: `Reply to ${who(m.pubkey)}` });
          answer.setAttribute("aria-label", `Reply to ${who(m.pubkey)}`);
          answer.addEventListener("click", () => aim(m));
          li.appendChild(answer);
        }
        log.appendChild(li);
      }
      count.textContent = messages.size ? ` ${messages.size}` + (!looking() && unseen ? ` · ${unseen} new` : "") : "";
      badge.hidden = !messages.size;
      badge.textContent = messages.size > 99 ? "99+" : String(messages.size);
      badge.classList.toggle("new", unseen > 0 && !looking());
      button.setAttribute("aria-label", `Trollbox, ${messages.size} message${messages.size === 1 ? "" : "s"}` + (unseen && !looking() ? `, ${unseen} new` : ""));
      if (atEnd || !looking()) log.scrollTop = log.scrollHeight;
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
      if (SPAM.test(e.content.normalize("NFKC"))) return;
      messages.set(e.id, { id: e.id, pubkey: e.pubkey, created_at: e.created_at, content: e.content.slice(0, 1000), parent: parentOf(e) });
      if (!looking() && e.created_at > loadedAt) unseen++;
      wantName(e.pubkey);
      render();
    }

    // NIP-10: the parent is the `e` tag marked "reply"; failing that, from clients that mark nothing, the last of several unmarked ones. The note is no parent.
    function parentOf(e) {
      const es = e.tags.filter((t) => t[0] === "e" && /^[0-9a-f]{64}$/.test(t[1] || ""));
      let parent = (es.find((t) => t[3] === "reply") || [])[1];
      if (!parent && !es.some((t) => t[3] === "root" || t[3] === "mention")) { const plain = es.filter((t) => !t[3]); if (plain.length > 1) parent = plain[plain.length - 1][1]; }
      return parent && parent !== NOTE ? parent : null;
    }

    // answering one message: the bar above the form says which, ✕ or Esc stops
    function aim(m) {
      replyTo = m ? { id: m.id, pubkey: m.pubkey } : null;
      replying.hidden = !replyTo;
      replyingTo.textContent = replyTo ? `↩ replying to ${who(m.pubkey)}: ${m.content.slice(0, 40)}${m.content.length > 40 ? "…" : ""}` : "";
      render();
      if (replyTo) text.focus();
    }
    cancel.addEventListener("click", () => { aim(null); text.focus(); });
    text.addEventListener("keydown", (event) => { if (event.key === "Escape" && replyTo) { event.preventDefault(); aim(null); } });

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
        const tags = [["e", NOTE, "", "root"]];
        if (replyTo) tags.push(["e", replyTo.id, "", "reply"]);
        for (const key of new Set([AUTHOR, replyTo?.pubkey].filter(Boolean))) tags.push(["p", key]);
        const e = await sign(1, tags, said);
        send(["EVENT", e]);
        if (replyTo) aim(null);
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
