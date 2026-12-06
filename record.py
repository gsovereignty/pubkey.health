"""The tracker's record: what is kept, who is asked, and the chain of headers on record.

A mixin: `self` is a Tracker (tracker.py), which brings the watchlist and
the handling of changes (watching.py).
"""
import json
import logging
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import proof
from electrum import Electrum, ElectrumError
from proof import ProofError

log = logging.getLogger("tracker")

LINES = 2                              # subscription lines by default for a Tracker made in code (the tests); tracker.py's own runs hold six
PAUSE = 1.0                            # seconds between batches on a line
BATCH = 20                             # requests to a line at a time
CHUNK = 2016                           # headers in one answer
WAIT = 60                              # seconds to wait for an answer, and to open a subscription line
OPEN = 20                              # seconds to open a spare line by: a server that stalls is not waited a minute on
RETRY = 30                             # seconds before a line that cannot be opened is tried again
LEFT_OUT = 6                           # hours a server that refused or asked to be left alone is left alone
UNREACHABLE = 1                        # hours a server that cannot be reached is traded for the next one for
FOLLOW_EVERY = 3600                    # seconds between asking where the tip is, new headers or not
LOOKBACK = 1008                        # blocks looked at behind the tip when the chain parts from the one on record
DISPUTED = (20, 40, 60, 90, 120, 180)  # seconds to wait before asking again while two servers disagree
RECHECK_EVERY = 24 * 3600              # the daily re-check
REBUILD_EVERY = 30                     # seconds at most between one writing of the site and the next
PING = 60                              # seconds between server.ping on an idle line: a server closes a silent one after two minutes
RATE_LIMIT = re.compile(r"retry after|rate limit|too many|slow down|exceeds", re.I)

SCHEMA = """
CREATE TABLE IF NOT EXISTS outputs (      -- one per tracked output; the watched ones are kept up to date
    txid TEXT NOT NULL, vout INTEGER NOT NULL,
    address TEXT NOT NULL, value INTEGER NOT NULL,
    created_height INTEGER NOT NULL, created_time INTEGER NOT NULL,
    scripthash TEXT NOT NULL,
    watched INTEGER NOT NULL,             -- 1 while the output is on the watchlist
    status TEXT NOT NULL,                 -- unspent | mempool | spent | flagged
    spend_txid TEXT, spend_height INTEGER, spend_time INTEGER, spend_hash TEXT,
    mempool_txid TEXT,                    -- a spend seen in the mempool and not in a block
    time_from TEXT NOT NULL,              -- scan | header | none | event: where a spent one's details come from
    by TEXT NOT NULL,                     -- starting | tracker
    coinbase INTEGER NOT NULL,            -- 1 for a mining reward
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (txid, vout));
CREATE TABLE IF NOT EXISTS events (         -- one per happening: a row, and a line in the log
    id INTEGER PRIMARY KEY, at INTEGER NOT NULL,
    kind TEXT NOT NULL,                     -- mempool | confirmed | reverted | expired | flagged | settled
    txid TEXT NOT NULL, vout INTEGER NOT NULL,
    spend_txid TEXT, height INTEGER, block_hash TEXT, block_time INTEGER,
    source TEXT NOT NULL,                   -- push | subscribe | sweep | recheck | reorg
    servers TEXT NOT NULL,                  -- which said so
    proof TEXT,                             -- a confirmed one: the transaction, the merkle branch, the header
    note TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS says (            -- what each server last said of a watched script: the status its subscription returns
    scripthash TEXT NOT NULL, server TEXT NOT NULL, status TEXT, at INTEGER NOT NULL,
    PRIMARY KEY (scripthash, server));
CREATE TABLE IF NOT EXISTS rechecks (        -- one row per daily re-check
    started INTEGER PRIMARY KEY, finished INTEGER NOT NULL, asked TEXT NOT NULL, changed INTEGER NOT NULL,
    disagreed INTEGER NOT NULL, note TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS txs (             -- transactions read, each asked for once
    txid TEXT PRIMARY KEY, raw TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS cleared (           -- a transaction read and found not to spend an output, so never read again for it
    txid TEXT NOT NULL, vout INTEGER NOT NULL, tx TEXT NOT NULL,
    PRIMARY KEY (txid, vout, tx));
CREATE TABLE IF NOT EXISTS found (            -- what the first sweep found to settle, until it is settled: a start takes up what a stop cut short
    scripthash TEXT PRIMARY KEY, at INTEGER NOT NULL, server TEXT NOT NULL, note TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def settled(entries):
    """What a history says is in blocks: (transaction, height) for each entry, the mempool left out."""
    return sorted((e["tx_hash"], e["height"]) for e in entries if e["height"] > 0)


def split(name):
    host, _, port = name.partition(":")
    return host, int(port or 50002)


class NoLine(OSError):
    """A line could not be opened in time. Not a ConnectionError: the client would then open it once more, and wait again."""


class Spare(Electrum):
    """A line to one server for a while, for what is asked in bulk: one request at a time, a pause after each."""

    def __init__(self, name, tracker):
        super().__init__(*split(name), fingerprint=tracker.pins.get(name), timeout=tracker.wait, tls=tracker.tls)
        self.name, self.tracker = name, tracker

    def connect(self):
        """Open under a deadline of our own: the socket's timeout has been seen to sit far past itself in a TLS handshake on a lossy link."""
        done, gave_up, outcome = threading.Event(), threading.Event(), {}

        def work():
            try:
                super(Spare, self).connect()
                if gave_up.is_set():       # opened too late: nobody waited for this line
                    self.close()
            except BaseException as e:      # reported in the caller
                if not gave_up.is_set():
                    outcome["error"] = e
            finally:
                done.set()

        threading.Thread(target=work, daemon=True, name=f"open {self.name}").start()
        if not done.wait(self.tracker.open_wait):
            gave_up.set()
            self.close()
            raise NoLine(f"{self.name}: no line within {self.tracker.open_wait:g} s")
        if "error" in outcome:
            raise outcome["error"]

    def call(self, calls):
        try:
            answers = super().call(calls)
        except OSError as e:                 # a certificate renewed is not another server: taken again on trust, as on first use
            if "different certificate" not in str(e):
                raise
            log.warning("%s: %s; taken again on trust, as on first use", self.name, e)
            self.pinned, _ = None, self.close()
            answers = super().call(calls)
        self.tracker.pinned(self.name, self.pinned)
        time.sleep(self.tracker.pause)
        return answers


class Record:
    """The tracker's record and its servers. `self` is a Tracker."""

    # what is kept

    def get(self, key, default=None):
        with self.lock:
            row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return default if row is None else row[0]

    def put(self, key, value):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, str(value)))
            self.db.commit()

    def pinned(self, name, fingerprint):
        """Keep a server's certificate, as taken on first use."""
        if fingerprint and self.pins.get(name) != fingerprint:
            self.pins[name] = fingerprint
            self.put("certificates", json.dumps(self.pins))

    def load(self):
        """Take the starting data on record: once, whole."""
        starting = sqlite3.connect(f"file:{self.starting_path}?mode=ro", uri=True)
        try:
            rows = starting.execute("SELECT txid, vout, address, value, created_height, created_time, scripthash, status, spend_txid, "
                                    "spend_height, spend_time, spend_hash, time_from, coinbase FROM outputs").fetchall()
            meta = dict(starting.execute("SELECT key, value FROM meta"))
        finally:
            starting.close()
        with self.lock:
            have = self.db.execute("SELECT count(*) FROM outputs").fetchone()[0]
            if have and have != len(rows):
                raise SystemExit(f"the record holds {have} outputs and the starting data {len(rows)}: the starting data is built once, "
                                 "and does not change under the record")
            if not have:
                self.db.executemany("INSERT INTO outputs (txid, vout, address, value, created_height, created_time, scripthash, watched, "
                                    "status, spend_txid, spend_height, spend_time, spend_hash, mempool_txid, time_from, by, coinbase, "
                                    "updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)", [
                    (t, v, a, value, ch, ct, h, status != "spent", "mempool" if status == "pending" else status,
                     s, sh, st, shash, s if status == "pending" else None, tf, "starting", cb)
                    for t, v, a, value, ch, ct, h, status, s, sh, st, shash, tf, cb in rows])
                self.db.executemany("INSERT OR REPLACE INTO meta VALUES (?,?)",
                                    [(key, meta.get(key, "")) for key in ("as_of_block", "as_of_time", "built_at", "servers")])
                self.db.commit()
                log.info("the starting data taken on record: %d outputs, %d of them watched", len(rows), sum(r[7] != "spent" for r in rows))

    def output(self, outpoint):
        with self.lock:
            return self.db.execute("SELECT * FROM outputs WHERE txid=? AND vout=?", outpoint).fetchone()

    def keep(self, statement, values):
        with self.lock:
            self.db.execute(statement, values)
            self.db.commit()

    def event(self, kind, outpoint, spend_txid=None, height=None, block_hash=None, block_time=None, source="", servers="", kept=None, note=""):
        """A row in `events`, and a line in the log."""
        txid, vout = outpoint
        with self.lock:
            self.db.execute("INSERT INTO events (at, kind, txid, vout, spend_txid, height, block_hash, block_time, source, servers, proof, note) "
                            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                            (int(time.time()), kind, txid, vout, spend_txid, height, block_hash, block_time, source, servers,
                             json.dumps(kept) if kept else None, note))
            self.db.commit()
        log.info("event %s: %s:%d %s%s(%s; %s)", kind, txid[:16], vout, f"by {spend_txid[:16]} " if spend_txid else "",
                 f"in block {height} " if height else "", note, source)
        self.dirty = True
        if getattr(self, "nostr", None) is not None and kind in ("mempool", "confirmed") and spend_txid:
            self.nostr.spend(txid, vout, spend_txid, height if kind == "confirmed" else 0)     # as a page would send it

    # the servers

    def left(self, name):
        until = self.left_out.get(name)
        return until is not None and until > time.time()

    def leave_out(self, name, why, hours=LEFT_OUT):
        """A server is left alone for a while: its spare line is closed, and a line held on it is traded for the next server."""
        self.left_out[name] = max(self.left_out.get(name, 0), time.time() + hours * 3600)     # never shortened by a later, smaller one
        self.put("left_out", json.dumps(self.left_out))
        for key, spare in [(key, spare) for key, spare in self.spares.items() if key[1] == name]:
            self.spares.pop(key, None)
            spare.close()
        log.warning("%s is left out for %g hours: %s", name, hours, why)
        self.line_servers = self.assign(self.line_servers)
        self.put("lines", json.dumps(self.line_servers))

    def assign(self, standing):
        """The servers for the lines, line by line.

        A server standing on a line that is not left out keeps it (a new
        server means subscribing everything again); a line without one gets
        the first candidate not taken and not left out.
        """
        standing = (list(standing) + [None] * self.num_lines)[:self.num_lines]
        taken = {name for name in standing if name in self.candidates and not self.left(name)}
        spare = iter([name for name in self.candidates if name not in taken and not self.left(name)])    # at once: `taken` changes below
        lines = []
        for name in standing:
            if name in taken:
                lines.append(name)
                taken.discard(name)
            else:
                lines.append(next(spare, None))
        return lines

    def unreachable(self, name, error):
        """Count a server that could not be opened: three times in ten minutes, and it is traded for the next one for an hour."""
        count, first = self.failing.get(name, (0, time.time()))
        count, first = (count + 1, first) if time.time() - first < 600 else (1, time.time())
        self.failing[name] = (count, first)
        if count >= 3:
            self.failing.pop(name, None)
            self.leave_out(name, f"not reached three times in ten minutes: {str(error)[:120]}", hours=UNREACHABLE)

    def reached(self, name):
        self.failing.pop(name, None)

    def up(self):
        """The lines that are open: not still being opened, which only the thread opening it may touch, and not lost."""
        return [line for line in self.lines if line.feed is not None and line.feed.opened and line.feed.down is None]

    def in_turn(self):
        """The servers to ask of next: those not left out, the lines' own last (they carry the subscriptions)."""
        busy = {line.server for line in self.lines if line.state != "waiting"}
        return [n for n in self.candidates if n not in busy and not self.left(n)] or [n for n in self.candidates if not self.left(n)]

    def spare(self, name):
        """This thread's line to `name`, for a while: opened when first needed. One to a thread: a line carries one request at a time."""
        mine = self.local.__dict__.setdefault("spares", {})
        if name not in mine:
            mine[name] = Spare(name, self)
            with self.lock:
                self.spares[(threading.get_ident(), name)] = mine[name]
        return mine[name]

    def drop_spare(self, name):
        """This thread's line to `name` is let go of: it will be opened again if needed."""
        spare = self.local.__dict__.get("spares", {}).pop(name, None)
        with self.lock:
            self.spares.pop((threading.get_ident(), name), None)
        if spare:
            spare.close()

    def ask(self, calls, prefer=None):
        """(answers, server): `calls` answered by an open line, `prefer` first; else by any server not left out.

        A request a server refuses comes back as the ElectrumError in its
        place; one every server refuses is raised as that.
        """
        order = ([prefer] if prefer else []) + [line.server for line in self.up()] + list(self.candidates)
        seen, last = set(), None
        for name in order:
            if name in seen or self.left(name):
                continue
            seen.add(name)
            feed = next((line.feed for line in self.up() if line.server == name), None)
            try:
                answers = feed.call(calls) if feed else self.spare(name).call(calls)
                if not isinstance(answers, list):
                    answers = [answers]
            except ElectrumError as e:       # the line itself said no to the whole batch
                answers = [e] * len(calls)
            except (ConnectionError, OSError) as e:
                last = e
                self.drop_spare(name)
                self.unreachable(name, e)
                continue
            for bad in [a for a in answers if isinstance(a, ElectrumError)]:
                if RATE_LIMIT.search(bad.message):
                    self.leave_out(name, f"it asks to be left alone: {bad.message[:120]}")
            answered = [a for a in answers if not isinstance(a, ElectrumError)]
            if answered:
                return answers, name
            last = answers[0]
        raise ConnectionError(f"no server answered ({last})")

    def headers(self, start, end, prefer=None):
        """(the raw headers of blocks `start` to `end`, the server): from the servers in turn, least used first."""
        names = ([prefer] if prefer and not self.left(prefer) else []) + sorted(self.in_turn(), key=lambda n: (self.used[n], self.candidates.index(n)))
        failed = []
        for name in dict.fromkeys(names):
            self.used[name] += 1
            count = end - start + 1
            try:
                answer = self.spare(name).call([("blockchain.block.headers", (start, count))])[0]
            except (ConnectionError, OSError, ElectrumError) as e:
                failed.append(f"{name}: {str(e)[:80]}")
                log.info("%s did not give the headers of blocks %d to %d: %s", name, start, end, str(e)[:120])
                self.drop_spare(name)
                if isinstance(e, (ConnectionError, NoLine)):
                    self.unreachable(name, e)
                continue
            if isinstance(answer, ElectrumError):
                failed.append(f"{name}: {answer.message[:80]}")
                continue
            raw = bytes.fromhex(answer["hex"])
            if answer.get("count") != count or len(raw) != 80 * count:
                failed.append(f"{name}: {answer.get('count')} headers for blocks {start} to {end}, not {count}")
                continue
            return [raw[i:i + 80] for i in range(0, len(raw), 80)], name
        raise ConnectionError(f"no server gave the headers of blocks {start} to {end}: " + "; ".join(failed))

    # the chain on record

    def bad_run(self, name, error, height):
        """A server's headers fail the checks: at two different blocks, and it is left out (one may be a block that was replaced).

        The same block, the same way, is said once however it was reached.
        """
        if not name or self.bad_at.get(name) == (height, str(error)):
            return
        self.bad_at[name] = (height, str(error))
        self.bad_runs[name] += 1
        log.warning("%s gave headers that fail the checks (%s); %d block(s) so far", name, error, self.bad_runs[name])
        if self.bad_runs[name] >= 2:
            self.bad_runs[name] = 0
            self.leave_out(name, f"it hands over headers that fail the checks: {str(error)[:120]}")

    def follow(self, height, raw=None, prefer=None):
        """Take the chain on record up to a tip at `height`, through whatever it parted from on the way.

        `raw` is that tip's header where a server pushed it. A new block
        that does not name our tip is not taken on its word: the run behind
        it is read and compared with what is on record. A server whose
        headers fail the checks is blamed once per block, however it was
        asked.
        """
        if self.chain.height() < 0:
            return self.sync(height)
        have = self.chain.height()
        if raw is not None and height <= have and self.chain.header(height).hash == proof.read_header(raw).hash:
            return                              # a tip we have: that server is behind, or it told us already
        failure, blamed = None, set()
        try:
            if raw is not None and height == have + 1:
                try:
                    self.chain.extend([raw])
                    log.info("block %d is taken on record", height)
                    self.moved = True
                    return
                except ProofError as e:
                    failure, blamed = e, {prefer}     # it does not name our tip, or is not mined to it: a longer look, below
            base = max(0, min(have, height) + 1 - self.lookback)
            for _ in range(4):
                raws, name = self.headers(base, height, prefer)
                try:
                    hashes = self.chain.check(base, raws)
                except ProofError as e:
                    if base > 0 and str(e) == f"block {base} does not name block {base - 1}":
                        base = max(0, base - self.lookback)     # it parted further back than we looked
                        continue
                    failure, blamed = e, blamed | {name}
                    raise
                break
            else:
                raise ProofError("the chain parts from the one on record further back than block 0")
            fork = max((h for h in range(base, min(have, height) + 1) if hashes[h - base] == self.chain.header(h).hash),
                       default=base - 1)
            if fork == have:                    # nothing parted: it only grew
                if height > have:
                    self.chain.take(have + 1, raws[have + 1 - base:])
                    self.moved = True
                return
            self.chain.take(fork + 1, raws[fork + 1 - base:])
            self.reorganised(fork, self.chain.height())
        finally:
            for name in blamed:
                self.bad_run(name, failure, height)
            if self.moved:
                self.moved = False
                self.flagged_again()             # what was flagged for a block that was not on record is asked about again

    def reorganised(self, fork, tip):
        """The chain on record parted from what stood at block `fork + 1`: a spend proved above that is no longer proved to be on it.

        Each is reverted and its output asked about again: the spend may
        be in the new branch, back in the mempool, or gone.
        """
        log.warning("the chain parted from the one on record at block %d; the tip is now block %d", fork + 1, tip)
        with self.lock:
            rows = self.db.execute("SELECT txid, vout, scripthash, spend_txid, spend_height, spend_hash, spend_time FROM outputs "
                                   "WHERE status='spent' AND by='tracker' AND spend_height > ?", (fork,)).fetchall()
        for row in rows:
            self.event("reverted", (row["txid"], row["vout"]), row["spend_txid"], row["spend_height"], row["spend_hash"], row["spend_time"],
                       "reorg", note=f"block {row['spend_height']} is no longer on the chain on record")
            self.watch_again((row["txid"], row["vout"]), row["scripthash"])

    def chunk(self, span):
        """(the raw headers of the blocks in `span`, the server), or as a string why no server gave them.

        They are not checked here: a chunk can be checked only once the
        block before it is on record.
        """
        for attempt in range(3):
            try:
                return self.headers(*span)
            except ConnectionError as e:
                failure = e
        return str(failure)

    def sync(self, to):
        """From where the chain on record stands to block `to`: in chunks, each checked before it is taken on.

        The chunks are read ahead, four lines at a time and each at its
        own pace of a request a second, and taken on record in order.
        """
        at, started = self.chain.height() + 1, time.time()
        spans = [(start, min(to, start + CHUNK - 1)) for start in range(at, to + 1, CHUNK)]
        log.info("the chain on record starts at block %d; bringing it to %d", at - 1, to)
        with ThreadPoolExecutor(min(4, max(1, len(self.in_turn())))) as pool:
            for span, fetched in zip(spans, pool.map(self.chunk, spans)):
                for attempt in range(3):
                    if isinstance(fetched, str):          # no server gave this chunk
                        log.error("%s; the chain on record stops at block %d", fetched, span[0] - 1)
                        return False
                    raws, name = fetched
                    try:
                        self.chain.extend(raws)
                        break
                    except ProofError as e:
                        self.bad_run(name, e, span[0])
                        log.warning("%s gave the headers of blocks %d to %d, and they fail the checks (%s); asked of another", name, *span, e)
                        fetched = self.chunk(span)
                else:
                    log.error("the headers of blocks %d to %d fail the checks on every server asked; the chain on record stops at block %d",
                              *span, span[0] - 1)
                    return False
                if (span[1] + 1) % (CHUNK * 50) == 0:
                    log.info("the chain on record reaches block %d of %d, %d s", span[1], to, time.time() - started)
        log.info("the chain on record runs from the genesis block to block %d (%d headers in %d s)",
                 self.chain.height(), self.chain.height() + 1, time.time() - started)
        self.flagged_again()
        return True

    def follow_tip(self):
        """Ask where the tip is and take the chain on record up to it, whether or not a new header was pushed."""
        try:
            answers, server = self.ask([("blockchain.headers.subscribe", ())])
        except ConnectionError as e:
            log.warning("no server says where the tip is: %s", e)
            return
        tip = answers[0]
        if isinstance(tip, dict) and isinstance(tip.get("hex"), str):
            try:
                self.follow(tip["height"], bytes.fromhex(tip["hex"]), server)
            except (ProofError, ConnectionError, OSError, ValueError) as e:
                log.error("the chain on record stays at block %d: %s", self.chain.height(), e)

    def check_starting(self):
        """The starting data's block times and hashes against the headers on record: asked of nobody."""
        checked = off = 0
        with self.lock:
            rows = self.db.execute("SELECT txid, vout, spend_height, spend_time, spend_hash, time_from FROM outputs "
                                   "WHERE status='spent' AND by='starting'").fetchall()
        for txid, vout, height, block_time, block_hash, time_from in rows:
            if not self.chain.on_record(height):
                continue
            header = self.chain.header(height)
            checked += 1
            if header.time != block_time or (block_hash and header.hash != block_hash):
                off += 1
                log.error("%s:%d: the starting data says block %d was at %d%s, the header on record at %d (%s)",
                          txid[:16], vout, height, block_time, f" with hash {block_hash[:16]}" if block_hash else "", header.time, header.hash[:16])
        log.info("the starting data against the chain on record: %d known spent checked, %d off", checked, off)
        return checked, off
