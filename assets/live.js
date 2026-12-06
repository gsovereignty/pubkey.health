/* The page's own watching.

The page is static and whole in itself. Last of all in it comes every output not known spent, each with its script's hash, the transaction and output that
made it, and the status the servers last gave the script (build_site.watchlist). This subscribes them on public Electrum servers that a browser can speak
to, a line to each server there is, and shares the work out as it goes: each line takes the next batch when it is ready for one, so a quick server takes
more and a slow one less. First every script once, on whichever line is free; then each a second time, on a line to another operator (keff.org's two
servers count as one), so that one server's word is checked by another's. A line lost gives its scripts back to the rest. A status other than the one
the page carries — on subscribing, or pushed afterwards — is a spend to look into: the history and the transaction are read, and the spend goes to the list on the page (spends.js), in the mempool first. The
page carries no spend in the mempool: spends there come from the servers alone. An output the tracker last saw spent in the mempool is looked into
whatever the servers say: it may still be there, in a block, replaced, or gone by now.

Nothing seen here is written anywhere. What the tracker finds is baked into the page by the next build, so that nobody asks for it again; until then, and
without any tracker at all, this page finds it on its own. It asks about nothing else, a batch of twenty requests a second on a line at most, and a server
that refuses, or keeps failing, is left out.

Pages tell each other, on nostr. Each page listens on a few public relays for spend events (kind 30078, `t` pubkey-health-spend, `d` naming the output
spent, a `spend` tag naming the transaction that spends it and a `height` tag, 0 in the mempool, with 12 bits of proof of work, NIP-13), from any key. An
event proves nothing: one naming an output on this page's list is a hint, looked into on the servers like any change, so that a page shows a spend before
its own subscribing reaches it, and never shows one the servers do not. When a page finds a spend that no event names yet as it is (the same transaction,
and as much in a block or not), it waits a moment, 2 to 15 s, and if none has come by then, publishes one, under a key made for this page alone.

    ?live=off     no watching (the chip in the head then says only the tip the page was built at)
    ?watch=N      only the first N outputs of the list (to try it)
    ?nostr=off    no listening on, or publishing to, relays; ?nostr=quiet listens but does not publish (as on this machine, 127.0.0.1, unless ?nostr=on)
    ?relay=URL    on this machine only: that relay in place of the public ones (to try it against fake_relay.mjs)
*/
(() => {
  "use strict";
  document.addEventListener("DOMContentLoaded", () => {
    const query = new URLSearchParams(location.search);
    if (query.get("live") === "off") return;
    const data = JSON.parse(document.getElementById("data").textContent);
    const packed = document.getElementById("watch");
    const here = ["127.0.0.1", "localhost", "[::1]"].includes(location.hostname);
    const nostr = query.get("nostr") || (here ? "quiet" : "on");                     // on | quiet | off
    const relay = here && query.get("relay");
    if (data.watch && packed) start(data, packed.textContent.trim(), Number(query.get("watch")) || Infinity, nostr, relay ? [relay] : null, here);
  });

  function start(data, blob, limit, nostr, relayList, here) {
    const RECORD = 74;                  // bytes per output: script hash 32, transaction 32, output 1, a flag 1, status 8
    const BATCH = 20, PAUSE = 1000;     // a batch of twenty requests, one a second, on a line: sent at that pace whatever the answer's delay
    const LOOK = 4;                     // history entries looked into, the newest first
    const ANSWER = 30 * 1000, DOWN = 30 * 1000, PING = 60 * 1000, LEFT_OUT = 6;
    const SPREAD = 2, FLIGHTS = 2, MAX_LINES = 8, SCAN = 5000;   // each script on two operators' servers; batches out on a line at once; lines; looked at per pull
    const REFUSES = /retry after|rate limit|too many|slow down|exceeds/i;
    const CANDIDATES = data.servers;     // who may be asked, best first (build_site.SERVERS, written into the page): the first two standing hold the lines
    const HEX = Array.from({ length: 256 }, (_, i) => i.toString(16).padStart(2, "0"));
    const hex = (bytes) => Array.from(bytes, (b) => HEX[b]).join("");
    const nf = (n) => n.toLocaleString("en-US");

    // what the page carries: { script hash → [output, …] }, in the order to be watched
    const bytes = Uint8Array.from(atob(blob), (c) => c.charCodeAt(0));
    const byHash = new Map();
    for (let at = 0; at + RECORD <= bytes.length && byHash.size < limit; at += RECORD) {
      const hash = hex(bytes.subarray(at, at + 32));
      const entry = { hash, txid: hex(bytes.subarray(at + 32, at + 64)), vout: bytes[at + 64], known: bytes[at + 65] >= 1,
                      carried: bytes[at + 65] === 2,       // the tracker last saw it spent in the mempool: looked into whatever the servers say, once
                      status: hex(bytes.subarray(at + 66, at + RECORD)), lines: new Set(), due: 0 };
      if (!byHash.has(hash)) byHash.set(hash, []);
      byHash.get(hash).push(entry);
    }
    const hashes = [...byHash.keys()];
    // who has which script: sent or answered, by line, and how many lines have answered for it
    const cover = new Map(hashes.map((hash) => [hash, new Set()]));
    const answers = new Map(hashes.map((hash) => [hash, 0]));
    let once = 0, twice = 0, first = 0, second = 0;              // scripts answered on one line, on two; where each pass is up to
    const operator = (line) => line.name.split(":")[0].split(".").slice(-2).join(".");
    const count = (hash, by) => {
      const was = answers.get(hash), now = was + by;
      answers.set(hash, now);
      if (by > 0) { if (now === 1) once++; if (now === 2) twice++; }
      else { if (was === 1) once--; if (was === 2) twice--; }
    };
    function pull(line, n) {                                     // the next scripts for this line: never sent anywhere first, then a second operator's
      const out = [];
      for (let i = first; i < hashes.length && out.length < n; i++) {
        if (!cover.get(hashes[i]).size) out.push(hashes[i]);
        if (i === first) first++;
      }
      const mine = operator(line);
      for (let i = second, seen = 0; i < hashes.length && out.length < n && seen < SCAN; i++, seen++) {
        const on = cover.get(hashes[i]);
        if (on.size >= SPREAD || out.includes(hashes[i])) { if (i === second) second++; continue; }
        if (!on.size || [...on].some((other) => operator(other) === mine)) continue;   // the first pass's, or this operator's already
        out.push(hashes[i]);
        if (i === second && on.size + 1 >= SPREAD) second++;
      }
      return out;
    }
    function release(line, all) {                                // a line's scripts given back: those waiting for an answer, and (all) those answered
      for (const hash of line.pending) cover.get(hash).delete(line);
      line.pending.clear();
      if (all) {
        for (const hash of line.mine) { cover.get(hash).delete(line); count(hash, -1); }
        line.mine.clear();
      }
      line.flights = [];
      first = second = 0;
    }
    const byOutput = new Map();          // transaction:output → its entry, for what relays tell of
    for (const scripts of byHash.values()) for (const entry of scripts) byOutput.set(`${entry.txid}:${entry.vout}`, entry);

    // who is left out, and until when
    const KEY = "sleeping-coins.left-out";
    let left = {}, note = "", running = true, busy = null;
    try { left = JSON.parse(localStorage.getItem(KEY) || "{}") || {}; } catch { left = {}; }
    const isOut = (url) => (left[url] || 0) > Date.now();
    const leftOut = (url, why, hours = LEFT_OUT) => {
      left[url] = Date.now() + hours * 3600 * 1000;
      try { localStorage.setItem(KEY, JSON.stringify(left)); } catch { /* a browser that keeps nothing: this page only */ }
      note = `${url.slice(6)} is left out: ${why}`;
    };

    class Line {                         // one line to a server: a version said once, then what is asked and what is pushed
      constructor(url) {
        this.url = url;
        this.name = url.slice(6);
        this.socket = null;                   // the WebSocket
        this.state = "new";                   // new | opening | up | down | out
        this.said = new Map();                // what this line last said of each script
        this.waiting = new Map();             // what is waited for, by id
        this.batch = BATCH;
        this.pending = new Set();             // scripts sent on this line, not yet answered
        this.mine = new Set();                // and answered: subscribed here
        this.flights = [];                    // the batches of subscriptions out on it: { at, left }
        this.nextAt = this.pingAt = this.retryAt = 0;
        this.next = 0;
        this.failing = [0, 0];           // lines that came to nothing: [how many, the first when]
        this.tip = 0;                         // the height of the newest block the server has told of
      }

      open() {
        if (this.socket || isOut(this.url)) return;
        this.state = "opening";                // from the beginning again: a new line is told nothing
        this.said = new Map();
        release(this, true);
        this.tip = 0;
        let socket;
        try { socket = new WebSocket(this.url); } catch { return this.fail("it cannot be opened"); }
        this.socket = socket;
        const giveUp = setTimeout(() => this.fail("no line within 20 s"), 20000);
        socket.onopen = () => this.call("server.version", ["sleeping-coins-site/1.0", "1.4"]).then((answer) => {   // said once a line: a second is refused
          clearTimeout(giveUp);
          this.state = "up";
          this.nextAt = this.pingAt = 0;
          this.call("blockchain.headers.subscribe", []).then((header) => { this.tip = Math.max(this.tip, (header && header.height) || 0); }, () => {});
        }, (error) => { clearTimeout(giveUp); this.fail(String(error)); });
        socket.onmessage = (event) => this.take(event.data);
        socket.onclose = () => this.lost();
      }

      call(method, params, wait = ANSWER) {
        return new Promise((resolve, reject) => {
          const id = this.next++;
          const timer = setTimeout(() => { this.waiting.delete(id); reject("no answer"); this.fail(`no answer within ${Math.round(wait / 1000)} s`); }, wait);
          this.waiting.set(id, { resolve: (value) => { clearTimeout(timer); resolve(value); }, reject: (error) => { clearTimeout(timer); reject(error); } });
          this.socket.send(JSON.stringify({ jsonrpc: "2.0", id, method, params }));
        });
      }

      subscribe(batch) {                 // `batch` scripts at once; what each says of them goes to heard()
        const flight = { at: Date.now(), left: batch.length, ids: new Set(), hashes: batch };
        this.flights.push(flight);
        for (const hash of batch) { cover.get(hash).add(this); this.pending.add(hash); }
        this.socket.send(JSON.stringify(batch.map((hash) => {
          const id = this.next++;
          flight.ids.add(id);
          this.waiting.set(id, { hash, flight });
          return { jsonrpc: "2.0", id, method: "blockchain.scripthash.subscribe", params: [hash] };
        })));
      }

      take(text) {
        let replies;
        try { replies = JSON.parse(text); } catch { return; }
        for (const reply of Array.isArray(replies) ? replies : [replies]) {
          if (!reply || typeof reply !== "object") continue;
          if (reply.method) {                                      // a notification: a script changed, a new block
            if (reply.method === "blockchain.scripthash.subscribe") this.heard(reply.params[0], reply.params[1], true);
            else if (reply.method === "blockchain.headers.subscribe") this.tip = Math.max(this.tip, (reply.params[0] && reply.params[0].height) || 0);
            continue;
          }
          const waiting = this.waiting.get(reply.id);
          if (!waiting) continue;
          this.waiting.delete(reply.id);
          if (reply.error) {
            const message = String(reply.error.message || "refused");
            if (REFUSES.test(message) && !(waiting.hash && /batch/i.test(message))) this.refused(message);   // too large a batch is no refusal of ours
            if (waiting.hash) this.missed(message); else waiting.reject(message);
          } else if (waiting.hash) this.heard(waiting.hash, reply.result, false);
          else waiting.resolve(reply.result);
          if (waiting.hash) this.answered(waiting.flight);
        }
      }

      answered(flight) {                // one of a batch's answers in: the batch done, its scripts count as subscribed
        if (!this.flights.includes(flight) || --flight.left > 0) return;
        this.flights.splice(this.flights.indexOf(flight), 1);
        for (const hash of flight.hashes) {
          if (!this.pending.delete(hash)) continue;
          this.mine.add(hash);
          count(hash, 1);
        }
      }

      heard(hash, status, pushed) {
        const scripts = byHash.get(hash);
        if (!scripts || typeof status !== "string") return;
        const was = this.said.get(hash);
        if (was === status) return;
        this.said.set(hash, status);
        for (const entry of scripts) {                             // on subscribing: not what the page carries, or one last seen spent in the mempool; after: not what this line said
          if (pushed ? was !== undefined : entry.known && (entry.carried || status.slice(0, 16) !== entry.status)) change(entry, this);
        }
      }

      missed(message) {                  // a whole batch refused for its size: a smaller one, and the same scripts again
        if (!/batch/i.test(message)) return;
        for (const [id, waiting] of [...this.waiting]) if (waiting.hash) this.waiting.delete(id);
        release(this, false);
        this.batch = Math.max(1, Math.floor(this.batch / 2));
        this.nextAt = Date.now() + PAUSE;
      }

      refused(message) {
        leftOut(this.url, `it asked to be left alone (${message.slice(0, 80)})`);
        this.close();
        this.state = "out";
        release(this, true);
      }

      fail(why) {
        this.close();
        this.lost(why);
      }

      lost(why = "its line was lost") {
        if (this.state === "down" || this.state === "out") return;
        this.close();
        this.state = "down";
        release(this, true);
        for (const waiting of this.waiting.values()) if (waiting.reject) waiting.reject(why);
        this.waiting.clear();
        if (!running) return;
        const [count, first] = this.failing, now = Date.now();
        this.failing = now - first < 600000 ? [count + 1, first] : [1, now];
        this.retryAt = now + DOWN;
        if (this.failing[0] >= 3) {       // thrice in ten minutes: left out for an hour, and another server taken
          leftOut(this.url, `not reached three times in ten minutes (${why})`, 1);
          this.state = "out";
          this.failing = [0, 0];
        }
      }

      close() {
        const socket = this.socket;
        this.socket = null;
        if (socket) { socket.onopen = socket.onmessage = socket.onclose = null; try { socket.close(); } catch { /* gone already */ } }
      }
    }

    // a line to each server, up to eight; one left out is traded for the next not yet in use
    const lines = CANDIDATES.slice(0, MAX_LINES).map((url) => new Line(url));
    const stand = () => lines.forEach((line, at) => {
      if (line.state !== "out") return;
      const next = CANDIDATES.find((url) => !isOut(url) && !lines.some((other) => other.url === url));
      if (!next) return;
      lines[at] = new Line(next);
      lines[at].open();
    });

    // a change is looked into, one at a time: the history of the script, then the newest transactions in it
    const queue = [];
    const found = new Map();             // transaction:output → { entry, spends: Map(transaction → { tx, height, lines, at, time }) }
    const SETTLE = 1500;                 // both lines tell of a change within a moment of each other: it is looked into once, after that
    const change = (entry, line, first) => {
      if (line) entry.lines.add(line);                                 // none: a relay told of it, and any line may be asked
      entry.due = Date.now() + (first ? 0 : SETTLE);
      if (first) { const at = queue.indexOf(entry); if (at >= 0) queue.splice(at, 1); queue.unshift(entry); }   // the tracker's word: looked into first
      else if (!queue.includes(entry)) queue.push(entry);            // and again whenever its status changes after: a spend in the mempool, mined
    };
    const look = async (entry) => {
      const line = [...entry.lines].reverse().find((l) => l.state === "up") || lines.find((l) => l.state === "up");
      if (!line) { entry.due = Date.now() + DOWN; queue.push(entry); return; }   // no line to ask now: again when one is back
      try {
        const history = await line.call("blockchain.scripthash.get_history", [entry.hash]);
        if (!Array.isArray(history)) return;
        const order = (item) => (item.height > 0 ? 1e9 - item.height : 1e12);         // the mempool first, then the newest block
        for (const item of history.slice().sort((x, y) => order(y) - order(x)).slice(0, LOOK)) {
          if (item.tx_hash === entry.txid) continue;                                   // the one that made the output
          const raw = await line.call("blockchain.transaction.get", [item.tx_hash]);
          if (typeof raw !== "string" || !spends(raw, entry.txid, entry.vout)) continue;
          const record = addSpend(entry, item, line);
          announce(record);
          return describe(record, history, line);
        }
        if (entry.carried && show) show.gone(`${entry.txid.slice(0, 12)}:${entry.vout}`);   // last seen spent in the mempool, and nothing spends it now: not a spend
        entry.carried = false;
      } catch { entry.due = Date.now() + DOWN; queue.push(entry); }   // could not be looked into now: again in half a minute
    };
    const addSpend = (entry, item, line) => {
      const key = `${entry.txid}:${entry.vout}`;
      if (!found.has(key)) found.set(key, { entry, spends: new Map(), value: null, created: 0 });
      const record = found.get(key);
      if (!record.spends.has(item.tx_hash)) record.spends.set(item.tx_hash, { tx: item.tx_hash, lines: new Set(), at: Date.now(), time: 0 });
      const spend = record.spends.get(item.tx_hash);
      spend.height = item.height;
      for (const other of entry.lines) spend.lines.add(other.name);   // every line that told of it
      return record;
    };
    const describe = async (record, history, line) => {         // what it was worth, when it was made, and when the block came
      try {
        if (record.value == null) {
          const made = await line.call("blockchain.transaction.get", [record.entry.txid]);
          record.value = typeof made === "string" ? outputValue(made, record.entry.vout) : null;
        }
        const funding = history.find((item) => item.tx_hash === record.entry.txid);
        if (funding && !record.created) record.created = headerTime(await line.call("blockchain.block.header", [funding.height]));
        const spend = best(record);
        if (spend && spend.height > 0 && !spend.time) spend.time = headerTime(await line.call("blockchain.block.header", [spend.height]));
      } catch { /* shown without it */ }
      renderItems();
    };
    const best = (record) => {                                  // the spend to show: in a block, the first; else the newest in the mempool
      const spends = [...record.spends.values()];
      return spends.filter((s) => s.height > 0).sort((x, y) => x.height - y.height)[0] || spends.sort((x, y) => y.at - x.at)[0];
    };
    // the servers' answers, read from the bytes
    const bytesOf = (text) => Uint8Array.from(typeof text === "string" && text.length % 2 === 0 ? text.match(/../g) || [] : [], (c) => parseInt(c, 16));
    function varint(b, at) {                                    // [the value, how many bytes]
      const first = b[at++];
      if (first < 0xfd) return [first, 1];
      const width = first === 0xfd ? 2 : first === 0xfe ? 4 : 8;
      let value = 0;
      for (let i = 0; i < width; i++) value += b[at + i] * 2 ** (8 * i);
      return [value, 1 + width];
    }
    function inputs(text, visit) {                              // each input's (transaction, output) to visit(), which returns true to stop
      const b = bytesOf(text);
      if (b.length < 10) return false;
      let at = 4;
      if (b[at] === 0 && b[at + 1] === 1) at += 2;              // a transaction with witnesses
      let [count, size] = varint(b, at);
      at += size;
      for (let i = 0; i < count && at + 41 <= b.length; i++) {
        const index = b[at + 32] + b[at + 33] * 256 + b[at + 34] * 65536 + b[at + 35] * 2 ** 24;
        if (visit(hex(b.subarray(at, at + 32).reverse()), index)) return true;
        at += 36;
        const [length, n] = varint(b, at);
        at += n + length + 4;
      }
      return false;
    }
    const spends = (text, txid, vout) => inputs(text, (prev, index) => prev === txid && index === vout);
    function outputValue(text, vout) {
      const b = bytesOf(text);
      let at = 4;
      if (b[at] === 0 && b[at + 1] === 1) at += 2;
      let [count, size] = varint(b, at);
      at += size;
      for (let i = 0; i < count; i++) { at += 36; const [length, n] = varint(b, at); at += n + length + 4; }
      [count, size] = varint(b, at);
      at += size;
      for (let i = 0; i < count; i++) {
        if (i === vout) { let value = 0; for (let k = 0; k < 8; k++) value += b[at + k] * 2 ** (8 * k); return value; }
        const [length, n] = varint(b, at + 8);
        at += 8 + n + length;
      }
      return null;
    }
    const headerTime = (text) => parseInt(String(text).slice(136, 144).match(/../g).reverse().join(""), 16);

    // what is shown: the list on the page (spends.js) takes each spend, and a line says how far the watching has got
    const show = window.sleepingSpends;
    function renderItems() {
      if (!show) return;
      show.add([...found.values()].flatMap((record) => {
        const spend = best(record);
        return spend ? [{ made: record.created || 0, moved: spend.height > 0 ? spend.time : Math.round(spend.at / 1000), sats: record.value,
                          key: `${record.entry.txid.slice(0, 12)}:${record.entry.vout}`, tx: spend.tx, mempool: spend.height <= 0 }] : [];
      }));
    }
    function renderState() {
      if (!show) return;
      const standing = lines.filter((line) => line.state !== "out"), up = standing.filter((line) => line.state === "up");
      const names = (these) => these.map((line) => line.name.split(":")[0]).join(", ");
      let text;
      if (!up.length) text = `Not watching: no line to ${names(standing) || "any server"}`;
      else {
        const down = standing.filter((line) => line.state !== "up");
        text = (once < hashes.length ? `Watching ${nf(once)} of ${nf(hashes.length)}` : `Watching all ${nf(hashes.length)}`)
             + ` outputs not known spent for a spend, shared out over ${up.length} server${up.length === 1 ? "" : "s"} (${names(up)})`
             + (once >= hashes.length && twice < hashes.length ? `; ${nf(twice)} checked on a second` : "")
             + (down.length ? `; back to ${names(down)} in a moment` : "");
      }
      const told = relays.filter((relay) => relay.up).length;
      if (told) text += ` · listening on ${told} nostr relay${told === 1 ? "" : "s"}` + (heard ? `, ${nf(heard)} spend${heard === 1 ? "" : "s"} told of` : "");
      show.state(text + (note ? ` · ${note}` : ""));
    }

    // the chip in the head: whether the page is caught up with the servers' tip. LIVE once some line has every output subscribed and no
    // spend is waiting to be looked into; SYNCING while it is getting there; OFFLINE with no line up, at the tip the page was built at
    const chips = [...document.querySelectorAll(".tip[data-built]")];
    const ago = (at) => { const s = Math.max(0, Math.round(Date.now() / 1000 - at)); return s < 90 ? `${s} s ago` : `${Math.round(s / 60)} min ago`; };
    let chipWas = "";
    function renderChip() {
      if (!chips.length) return;
      const built = Number(chips[0].dataset.built) || 0;
      const up = lines.filter((line) => line.state === "up");
      const tip = Math.max(0, ...up.map((line) => line.tip));
      const watched = once;
      const looking = queue.length + (busy ? 1 : 0);
      let sync, label, title;
      if (tracking() && (!tip || watched < hashes.length || looking)) {   // the tracker watches everything: live now, while this page catches up
        sync = "live";
        label = `LIVE · TIP ${nf(Math.max(tip, beat.tip))}`;
        title = `Watched all the time by pubkey.health's own tracker: it last said so ${ago(beat.at)}, at block ${nf(beat.tip)}, with all `
              + `${nf(beat.watched)} outputs not known spent subscribed. A spend it finds comes here on nostr at once, and is checked on the servers `
              + `before it is shown. This page is also subscribing them itself: ${Math.floor((100 * watched) / Math.max(1, hashes.length))}% so far`
              + (up.length ? `, on ${up.map((line) => line.name).join(" and ")}` : "") + `. The page was built at block ${nf(built)}.`;
      } else if (!up.length) {
        sync = "off";
        label = `OFFLINE · TIP ${nf(built)}`;
        title = `No line to an Electrum server: the list is as the page was built, at block ${nf(built)}.`;
      } else if (!tip || watched < hashes.length || looking) {
        sync = "sync";
        label = `SYNCING ${Math.floor((100 * watched) / Math.max(1, hashes.length))}%` + (tip ? ` · TIP ${nf(tip)}` : "");
        title = `Subscribed ${nf(watched)} of ${nf(hashes.length)} outputs not known spent on ${up.map((line) => line.name).join(" and ")}`
              + (looking ? `; ${nf(looking)} change${looking === 1 ? "" : "s"} being looked into` : "")
              + `. The page was built at block ${nf(built)}.`;
      } else {
        sync = "live";
        label = `LIVE · TIP ${nf(tip)}`;
        title = `Caught up to block ${nf(tip)}: every one of ${nf(hashes.length)} outputs not known spent is watched on `
              + `${up.map((line) => line.name).join(" and ")}, and a new spend shows as soon as a server tells of it. The page was built at block ${nf(built)}.`;
      }
      const now = sync + label + title;
      if (now === chipWas) return;
      chipWas = now;
      for (const chip of chips) {
        chip.dataset.sync = sync;
        chip.title = title;
        chip.innerHTML = `[ <i class="dot" aria-hidden="true"></i>${label} ]`;
      }
    }

    // nostr: spend events heard from relays, each a hint looked into on the servers; a spend found that no event names yet, published
    const RELAYS = ["wss://nos.lol", "wss://relay.primal.net", "wss://nostr.mom", "wss://relay.snort.social", "wss://offchain.pub",
                    "wss://nostr.bitcoiner.social", "wss://nostr.data.haus"];
    const KIND = 30078, TAG = "pubkey-health-spend", PREFIX = "pubkey.health:spend:", WORK = 12;
    const SINCE = 90 * 86400, HINTS = 300;            // how far back to ask (older spends are in the page already), and how many hints looked into at most
    const N = 0xfffffffffffffffffffffffffffffffebaaedce6af48a03bbfd25e8cd0364141n;
    const claims = new Map();            // transaction:output → [{ tx, height }] as events told of it
    const seen = new Set(), timers = new Map(), sent = new Map();
    let hints = 0, heard = 0;
    const digest = async (text) => hex(new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text))));
    const serial = (e) => JSON.stringify([0, e.pubkey, e.created_at, e.kind, e.tags, e.content]);
    const zeros = (id) => { let n = 0; for (const c of id) { const v = parseInt(c, 16); if (v) return n + Math.clz32(v) - 28; n += 4; } return n; };
    const tagOf = (e, name) => (e.tags.find((t) => Array.isArray(t) && t[0] === name) || [])[1];

    // the tracker's own events (nostr.py), under the key the page was built with: signatures checked, so they can be trusted
    const TRUSTED = /^[0-9a-f]{64}$/.test(data.tracker || "") ? data.tracker : null;
    const BEAT_TAG = "pubkey-health-heartbeat", BEAT_D = "pubkey.health:heartbeat", FRESH = 5 * 60;
    let beat = null;                     // the latest heartbeat: { at, tip, watched }
    const signed = async (e) => {
      try {
        if ((await digest(serial(e))) !== e.id || !/^[0-9a-f]{128}$/.test(e.sig || "")) return false;
        const b = (h) => Uint8Array.from(h.match(/../g), (x) => parseInt(x, 16));
        return await window.dormantVisit.verify(b(e.pubkey), b(e.id), b(e.sig));
      } catch { return false; }
    };
    async function heartbeat(e) {
      if (!TRUSTED || e.pubkey !== TRUSTED || tagOf(e, "d") !== BEAT_D || (beat && e.created_at <= beat.at)) return;
      if (!(await signed(e))) return;
      const tip = Number(tagOf(e, "tip")), watched = Number(tagOf(e, "watched"));
      if (Number.isInteger(tip) && tip > 0) beat = { at: e.created_at, tip, watched };
    }
    const tracking = () => beat && Date.now() / 1000 - beat.at < FRESH;     // the tracker has said, lately, that it watches everything

    async function hear(e) {                       // an event from a relay: well formed, its work done, about an output on the list
      if (!e || typeof e.id !== "string" || seen.has(e.id) || e.kind !== KIND || !Array.isArray(e.tags)) return;
      if (TRUSTED && e.pubkey === TRUSTED && tagOf(e, "t") === BEAT_TAG) return heartbeat(e);
      seen.add(e.id);
      if (tagOf(e, "t") !== TAG) return;
      const m = /^pubkey\.health:spend:([0-9a-f]{64}):(\d+)$/.exec(tagOf(e, "d") || "");
      const tx = tagOf(e, "spend"), height = Number(tagOf(e, "height"));
      if (!m || !/^[0-9a-f]{64}$/.test(tx || "") || !Number.isInteger(height)) return;
      const key = `${m[1]}:${m[2]}`, entry = byOutput.get(key);
      if (!entry || zeros(e.id) < WORK) return;    // not watched here (spent before the build, or never on the list), or no work
      try { if ((await digest(serial(e))) !== e.id) return; } catch { return; }
      const said = claims.get(key) || [];
      if (said.some((c) => c.tx === tx && (c.height > 0) === (height > 0))) return;
      said.push({ tx, height });
      claims.set(key, said);
      heard++;
      if (TRUSTED && e.pubkey === TRUSTED && (await signed(e))) change(entry, null, true);   // the tracker's: no limit, and first
      else if (hints++ < HINTS) change(entry);      // anyone's: looked into on the servers, as a change is
    }
    const named = (key, spend) => (claims.get(key) || []).some((c) => c.tx === spend.tx && (c.height > 0) === (spend.height > 0));

    function announce(record) {                    // a spend found on the servers: published, after a moment, if no event names it as it is
      if (nostr !== "on") return;
      const key = `${record.entry.txid}:${record.entry.vout}`;
      if (timers.has(key)) return;
      const due = () => { const s = best(record); return s && !named(key, s) && sent.get(key) !== `${s.tx}:${s.height > 0}` ? s : null; };
      if (!due()) return;
      timers.set(key, setTimeout(async () => {
        timers.delete(key);
        const spend = due();
        if (!spend) return;
        sent.set(key, `${spend.tx}:${spend.height > 0}`);
        try { publish(await event(key, spend)); } catch { sent.delete(key); }
      }, 2000 + Math.random() * 13000));
    }
    let secret = null;
    async function event(key, spend) {             // signed under this page's own key, with 12 bits of work
      const signer = window.dormantVisit;
      if (!signer) throw new Error("no signing");
      while (!secret) { const d = BigInt("0x" + hex(crypto.getRandomValues(new Uint8Array(32)))); if (d > 0n && d < N) secret = d; }
      const e = { pubkey: signer.xonly(secret), created_at: Math.floor(Date.now() / 1000), kind: KIND, content: "" };
      const tags = [["d", PREFIX + key], ["t", TAG], ["spend", spend.tx], ["height", String(Math.max(0, spend.height || 0))]];
      for (let nonce = 0; ; nonce++) {
        e.tags = [...tags, ["nonce", String(nonce), String(WORK)]];
        e.id = await digest(serial(e));
        if (zeros(e.id) >= WORK) break;
      }
      e.sig = hex(await signer.sign(Uint8Array.from(e.id.match(/../g), (b) => parseInt(b, 16)), secret, crypto.getRandomValues(new Uint8Array(32))));
      claims.set(key, [...(claims.get(key) || []), { tx: spend.tx, height: spend.height }]);
      seen.add(e.id);
      return e;
    }

    class Relay {                                  // one relay: asked once for the spend events, kept open for new ones
      constructor(url) { this.url = url; this.socket = null; this.up = false; this.fails = 0; }
      open() {
        if (this.socket || !running || this.fails >= 3) return;
        let socket;
        try { socket = new WebSocket(this.url); } catch { this.fails++; return; }
        this.socket = socket;
        socket.onopen = () => {
          this.up = true;
          socket.send(JSON.stringify(["REQ", "spends", { kinds: [KIND], "#t": [TAG], since: Math.floor(Date.now() / 1000) - SINCE, limit: 1000 }]));
          if (TRUSTED) socket.send(JSON.stringify(["REQ", "beat", { kinds: [KIND], authors: [TRUSTED], "#d": [BEAT_D], limit: 1 }]));
        };
        socket.onmessage = (m) => { try { const [word, , e] = JSON.parse(m.data); if (word === "EVENT") hear(e); } catch { /* not for us */ } };
        socket.onclose = () => {
          this.socket = null;
          if (!this.up) this.fails++;
          this.up = false;
          if (running) setTimeout(() => this.open(), 30000 * (this.fails + 1));
        };
      }
      send(e) { if (this.up) try { this.socket.send(JSON.stringify(["EVENT", e])); } catch { /* lost: the others have it */ } }
      close() { const s = this.socket; this.socket = null; if (s) { s.onclose = null; try { s.close(); } catch { /* gone */ } } }
    }
    const relays = nostr === "off" || !window.crypto?.subtle ? [] : (relayList || RELAYS).map((url) => new Relay(url));
    const publish = (e) => relays.forEach((relay) => relay.send(e));
    if (here) window.sleepingNostr = { hear, event, publish, claims, announce, found };   // on this machine only: to try it

    // the pace: a tick ten times a second, in a thread of its own so that a tab in the background is not slowed
    const median = (values) => { const s = values.slice().sort((a, b) => a - b); return s[Math.floor(s.length / 2)] || 0; };
    function tick() {
      stand();
      const now = Date.now();
      const tips = lines.filter((line) => line.state === "up" && line.tip).map((line) => line.tip);
      if (tips.length >= 3) for (const line of lines) {          // a server far from the others' tip is behind, or on another chain (Bitcoin Cash): left out
        if (line.state === "up" && line.tip && Math.abs(line.tip - median(tips)) > 6) {
          leftOut(line.url, `its tip, ${nf(line.tip)}, is not the others' (${nf(median(tips))})`, 24);
          line.close();
          line.state = "out";
          release(line, true);
        }
      }
      for (const line of lines) {
        if (line.state === "down" && now >= line.retryAt) line.open();
        if (line.state !== "up") continue;
        if (line.flights.some((flight) => now - flight.at > ANSWER)) { line.fail("no answer within 30 s"); continue; }
        if (now >= line.pingAt) { line.pingAt = now + PING; line.call("server.ping", [], 10000).catch(() => {}); }
        if (now >= line.nextAt && line.flights.length < FLIGHTS) {   // ready for more: the next batch of what is left, whoever is quickest takes most
          const batch = pull(line, line.batch);
          if (batch.length) line.subscribe(batch);
          line.nextAt = now + PAUSE;
        }
      }
      if (!busy && queue.length && Date.now() >= queue[0].due) busy = look(queue.shift()).finally(() => { busy = null; });
      renderState();
      renderChip();
    }
    let ticker;
    try {
      ticker = new Worker(URL.createObjectURL(new Blob(["setInterval(() => postMessage(0), 100)"], { type: "text/javascript" })));
      ticker.onmessage = tick;
    } catch { ticker = setInterval(tick, 100); }
    addEventListener("pagehide", () => {
      running = false;
      lines.forEach((line) => line.close());
      relays.forEach((relay) => relay.close());
      if (ticker.terminate) ticker.terminate(); else clearInterval(ticker);
    });
    lines.forEach((line) => line.open());
    relays.forEach((relay) => relay.open());
    tick();
  }
})();
