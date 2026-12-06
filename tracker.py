#!/usr/bin/env python3
"""The tracker: watch what is believed unspent, prove each spend, and keep the site rebuilt.

    python3 tracker.py --once           # catch up: subscribe everything, settle what changed, write the site, exit (some ten minutes)
    python3 tracker.py                  # run until stopped, keeping the site rebuilt
    python3 tracker.py --recheck        # ask every watched script's history again, from both lines, and exit
    python3 tracker.py --smoke          # one real recent spend through the four checks, and exit
    python3 tracker.py --check-starting # the starting data's block times against the chain on record, and exit

Nothing here needs a node. data/starting.sqlite says what was known; this
asks public Electrum servers only about the outputs it calls unspent or in
the mempool (the watchlist, which only shrinks) and about block headers.

Lines to several servers share the watched scripts out (Line, `--lines`,
six by default): each line takes the next batch when it is ready for one,
so a quick server takes more and a slow one less; every script goes first
on one line, then on a second to another operator, so that what one server
says is checked by another's. A line lost gives its scripts back to the
rest. A server new to a script is compared with what any server last said
of it: they all reckon a script's status alike. The first time it runs, the history of each is asked once,
to catch any spend since the answers were taken; from then on the status a
subscription returns is kept per server, and a later start has only to
subscribe again and compare. What a line pushes — a script changed, a new
block header — is handled by the main thread: the new transaction and its
merkle branch are read and checked by proof.py against the chain of headers
on record, which is checked from the genesis block. A spend is recorded in
the mempool first, then confirmed; reverted if it leaves the chain; expired
if it leaves the mempool unspent. Every event is a row in `events` and a
line in the log. When two servers disagree the output is flagged and
nothing is published as settled until they agree. Once a day every watched
script's history is asked again from the two lines it is on, and the two compared.

Being a good guest: a batch of at most 20 requests a second on a line, and
a server that refuses, asks to be asked more slowly, or hands over headers
that fail the checks is left out for hours.
"""
import argparse
import json
import logging
import queue
import sqlite3
import sys
import threading
import time
from collections import Counter, deque
from pathlib import Path

import nostr
import proof
from electrum import ElectrumError, Feed
from electrum_lookup import DEFAULT_SERVERS
from record import (BATCH, DISPUTED, FOLLOW_EVERY, LINES, LOOKBACK, OPEN, PAUSE, PING, REBUILD_EVERY, RECHECK_EVERY, RETRY, WAIT, SCHEMA,
                   split)
from record import Record
from watching import Watching

log = logging.getLogger("tracker")

CANDIDATES = list(DEFAULT_SERVERS) + [   # who may be asked, best first: the first `--lines` standing hold the subscriptions. Found on 5 December 2026
    "fulcrum.grey.pw:51002", "electrum.emzy.de:50002", "electrum.jhoenicke.de:50002",        # among the peers the known servers name, each giving the
    "bitcoinserver.nl:50002", "electrum.petrkr.net:50002", "electrum.loyce.club:50002",     # same status as the record for twenty watched scripts
    "fulcrum.sethforprivacy.com:50002", "bitcoin.mullvad.net:5010", "btc.reichster.de:50002",
    "electrum.bitrefill.dev:50002", "fulcrum-core.1209k.com:50002", "electrum.legalise.it:50002"]
CANDIDATES = [name for at, name in enumerate(CANDIDATES) if name not in CANDIDATES[:at]]
SPREAD = 2                             # lines each script is subscribed on, to different operators
SCAN = 5000                            # scripts looked at, at most, for one batch of the second pass
TRACKER_LINES = 6                      # lines the tracker holds by default


def operator(name):
    """Who runs a server, near enough: the last two labels of its name (e.keff.org and e2.keff.org are one); an address or the loopback is its own."""
    host = split(name)[0]
    if host == "localhost" or ":" in host or host.replace(".", "").isdigit():
        return name
    return ".".join(host.split(".")[-2:])


class Line:
    """One of the lines everything watched is subscribed on, held by a thread of its own.

    It opens the line, tells it what to watch, pings it now and then, and
    when it is lost does the same again; a server traded for another is
    picked up from `tracker.line_servers`.
    """

    def __init__(self, tracker, index):
        self.t, self.index = tracker, index
        self.server, self.feed, self.state, self.extra = None, None, "new", deque()
        self.pending, self.mine = set(), set()     # scripts sent on this line and not answered yet; and answered: subscribed here

    @property
    def done(self):
        return len(self.mine)

    def start(self):
        threading.Thread(target=self.hold, daemon=True, name=f"line {self.index}").start()

    def hold(self):
        while self.t.running:
            name = self.t.line_servers[self.index]
            if name is None:
                time.sleep(1)
                continue
            feed = Feed(*split(name), fingerprint=self.t.pins.get(name), notices=self.t.inbox, timeout=self.t.wait, tls=self.t.tls)
            self.t.release(self)                  # a new line is told nothing: what the last one had goes back to be shared out
            self.server, self.feed, self.state = name, feed, "opening"
            try:
                feed.open(self.t.wait)
                tip = feed.one("blockchain.headers.subscribe")
            except (ConnectionError, OSError, ElectrumError) as e:
                log.warning("%s: no line: %s", name, e)
                feed.close()
                self.t.unreachable(name, e)
                self.feed, self.state = None, "waiting"
                time.sleep(self.t.retry)
                continue
            self.t.reached(name)
            self.t.pinned(name, feed.pinned)
            self.state = "subscribing"
            self.t.inbox.put(("notice", name, {"method": "blockchain.headers.subscribe", "params": [tip]}))
            try:
                self.subscribe_all()
            except (ConnectionError, OSError, ElectrumError) as e:
                log.warning("%s: the line is lost while subscribing (%s); opening it again", name, e)
                feed.drop(str(e))
                self.t.release(self)
                self.t.unreachable(name, f"its line was lost while subscribing ({str(e)[:80]})")
                self.feed = None
                continue
            self.state, opened = "watching", time.time()
            log.info("%s: watching %d scripts, its share (%s)", name, self.done, feed.version)
            self.t.compared()
            failed = None
            try:
                self.idle()
            except (ConnectionError, OSError, ElectrumError) as e:     # a ping unanswered, a subscription refused: the line, not this thread
                failed = e
            finally:
                lost = (feed.down is not None or failed is not None) and self.t.running     # stopped on purpose is not a line lost
                if lost:
                    log.warning("%s: the line is lost after %d s (%s); opening it again in %d s", name, time.time() - opened,
                                feed.down or failed, self.t.retry)
                feed.drop("done with this line")
                self.t.release(self)
                self.feed, self.state = None, "waiting"
            if lost:
                self.t.unreachable(name, f"its line was lost after {time.time() - opened:.0f} s")     # thrice in ten minutes: traded for another for an hour
                time.sleep(self.t.retry)

    def subscribe(self, batch):
        """Subscribe `batch` of scripts on this line; what it says of them goes on record."""
        answers = self.feed.call([("blockchain.scripthash.subscribe", (h,)) for h in batch])
        self.t.heard(batch, answers, self.server, False)
        self.t.took(self, batch)

    def subscribe_all(self):
        """Take this line's share of the watchlist, a batch at a time, until nothing is left to share out.

        A later start needs only this and the comparison `heard` makes
        with the status kept from before.
        """
        while self.t.running:
            if self.t.line_servers[self.index] != self.server or self.t.left(self.server):
                return
            batch = self.t.pull(self, self.t.batch)
            if not batch:
                return
            self.subscribe(batch)
            time.sleep(self.t.pause)

    def idle(self):
        ping_at, pull_at = time.time() + self.t.ping_every, time.time() + self.t.pause
        while (self.t.running and self.feed.down is None and self.t.line_servers[self.index] == self.server
               and not self.t.left(self.server)):
            while self.extra:
                self.subscribe([self.extra.popleft()])
            if time.time() >= pull_at:           # what a lost line gave back, or a script watched again: taken up by whoever is free
                pull_at = time.time() + self.t.pause
                batch = self.t.pull(self, self.t.batch)
                if batch:
                    self.subscribe(batch)
            if time.time() >= ping_at:
                self.feed.one("server.ping")
                ping_at = time.time() + self.t.ping_every
            time.sleep(self.t.tick)


class Tracker(Record, Watching):
    def __init__(self, db_path, starting_path, site=None, candidates=CANDIDATES, pause=PAUSE, num_lines=LINES,
                 genesis=proof.GENESIS, limit=proof.LIMIT):
        self.db_path = Path(db_path)
        self.db = sqlite3.connect(self.db_path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=5000")
        self.lock = threading.RLock()        # one connection, shared: everything on it is serialised on this
        with self.lock:
            self.db.executescript(SCHEMA)
            self.db.commit()
        self.chain = proof.Chain(self.db, self.lock, genesis, limit)
        self.starting_path, self.site = Path(starting_path), Path(site) if site else None
        self.candidates, self.pause, self.num_lines = list(candidates), pause, num_lines
        self.wait, self.open_wait, self.retry, self.ping_every, self.tick = WAIT, OPEN, RETRY, PING, 0.2
        self.tls = True                         # off only for stand-in servers on the loopback, in the tests
        self.disputed, self.recheck_every, self.follow_every, self.lookback = DISPUTED, RECHECK_EVERY, FOLLOW_EVERY, LOOKBACK
        self.inbox, self.running, self.dirty, self.rebuild_at, self.rebuild_every = queue.Queue(), True, False, 0.0, REBUILD_EVERY
        self.skip_recheck = False
        self.batch = BATCH                       # scripts a line takes at a time
        self.once_limit, self.quiet_for = 2 * 3600, 5.0    # --once: how long to wait at most to catch up, and how quiet it must be before it goes
        self.building = threading.Event()  # set while the site is being written, in a thread of its own
        self.lines, self.spares, self.used, self.local = [], {}, Counter(), threading.local()
        self.failing, self.bad_runs, self.bad_at, self.parked, self.moved = {}, Counter(), {}, {}, False
        self.walk, self.next_follow, self.rechecked, self.compared_before = None, 0.0, False, False
        self.left_out = json.loads(self.get("left_out", "{}"))
        self.pins = json.loads(self.get("certificates", "{}"))
        self.said = {(h, s): status for h, s, status in self.db.execute("SELECT scripthash, server, status FROM says")}
        self.cleared = {(r[0], r[1], r[2]) for r in self.db.execute("SELECT txid, vout, tx FROM cleared")}
        self.pushed = {}                  # what the lines have pushed and what they say is not settled yet: off the record until it is
        self.load()
        self.line_servers = self.assign(json.loads(self.get("lines", "[]")))
        self.ref = {h: status for h, status in self.db.execute("SELECT scripthash, status FROM says ORDER BY rowid")}   # the last any server said
        self.watch = {}
        for txid, vout, h in self.db.execute("SELECT txid, vout, scripthash FROM outputs WHERE watched=1 ORDER BY scripthash, txid, vout"):
            self.watch.setdefault(h, []).append((txid, vout))
        self.order = sorted(self.watch)          # the order scripts are shared out in
        self.cover = {h: set() for h in self.order}  # script → the lines it is sent on, answered or not
        self.first = self.second = 0             # how far each pass has got through `order`
        self.compared_done = False
        self.nostr, self.next_beat, self.beating = None, 0.0, False   # spend events and heartbeats on nostr (nostr.py): always-on runs only

    # sharing the watchlist out between the lines

    def pull(self, line, n):
        """The next `n` scripts for `line`: first any on no line, then any on one line only, of another operator than this one's."""
        with self.lock:
            out = []
            while self.first < len(self.order) and len(out) < n:
                h = self.order[self.first]
                self.first += 1
                if h in self.watch and not self.cover[h]:
                    out.append(h)
            mine, seen, at = operator(line.server), set(out), self.second
            while at < len(self.order) and len(out) < n and at - self.second < SCAN:
                h = self.order[at]
                on = self.cover[h]
                if h not in self.watch or len(on) >= SPREAD:
                    if at == self.second:
                        self.second += 1
                elif on and h not in seen and not any(operator(other.server) == mine for other in on):
                    out.append(h)
                    if at == self.second and len(on) + 1 >= SPREAD:
                        self.second += 1
                at += 1
            for h in out:
                self.cover[h].add(line)
            line.pending.update(out)
            return out

    def took(self, line, batch):
        """A line has answered for a batch: those scripts are subscribed there."""
        with self.lock:
            for h in batch:
                if h in line.pending:
                    line.pending.discard(h)
                    line.mine.add(h)
        if not self.compared_done:
            self.compared()

    def release(self, line):
        """A line lost, or opened anew: what it had goes back to be shared out."""
        with self.lock:
            for h in line.pending | line.mine:
                if h in self.cover:
                    self.cover[h].discard(line)
            line.pending.clear()
            line.mine.clear()
            self.first = self.second = 0
            self.compared_done = False

    def coverage(self):
        """(scripts answered on a line, on two, watched, lines each should be on): the last is two, or one with a single operator up."""
        with self.lock:
            once = twice = 0
            for h in self.watch:
                n = sum(1 for line in self.cover.get(h, ()) if h in line.mine)
                once += n >= 1
                twice += n >= 2
            operators = {operator(line.server) for line in self.lines if line.server and line.state in ("subscribing", "watching")}
            return once, twice, len(self.watch), min(SPREAD, max(1, len(operators)))

    def covered(self):
        once, twice, total, need = self.coverage()
        return once >= total and (need < 2 or twice >= total)

    def covering(self, scripthash):
        """The servers of the open lines a script is subscribed on."""
        with self.lock:
            return [line.server for line in self.cover.get(scripthash, ()) if scripthash in line.mine and line.feed is not None
                    and line.feed.down is None]

    def start(self):
        self.lines = [Line(self, i) for i in range(self.num_lines)]
        for line in self.lines:
            line.start()

    def handle(self, *item):
        kind, rest = item[0], item[1:]
        try:
            {"notice": self.notice, "change": self.changed}[kind](*rest)
        except Exception:
            log.exception("not handled: %s %s", kind, str(rest)[:200])

    def run(self, once=False, until_recheck=False):
        """Start the lines, do what is due, and keep handling what comes in."""
        self.stop_when_rechecked = until_recheck
        self.start()
        if not self.get("swept_at"):
            self.sweep()
        if until_recheck:                      # after the sweep, which sets the first re-check a day off
            self.put("recheck_at", "0")
        with self.lock:
            found = self.db.execute("SELECT scripthash, server, note FROM found").fetchall()
        for scripthash, server, note in found:      # what a sweep found and a stop cut short: asked about again
            self.inbox.put(("change", scripthash, "sweep", f"{server} {note}"))
        self.follow_tip()
        if once:
            self.caught_up = self.catch_up()
        self.rebuild(wait=once)
        if once:
            return self.stop()
        while self.running:
            try:
                item = self.inbox.get(timeout=self.tick)
            except queue.Empty:
                item = None
            if item is not None and item[0] not in ("notice", "change"):     # straight from a line: (server, what it pushed)
                item = ("notice", *item)
            now = time.time()
            try:
                self.turn(now, item)
            except Exception:              # whatever goes wrong in one turn, the next begins: the tracker is not attended
                log.exception("this turn went wrong; the next begins")
        while self.building.is_set():       # a site being written is finished
            time.sleep(self.tick)

    def catch_up(self):
        """For --once: wait until every line has subscribed the whole watchlist (what changed while nothing was watching shows as a status other
        than the one kept), and everything that turned up has been settled; then go. The site is written once, at the end.

        Each line takes a batch a second of what is left, and every script
        goes on two of them, so with some 33,000 scripts on six lines this
        takes some ten minutes. It gives up after
        `once_limit` seconds, and writes what it has.
        """
        started = said = last = time.time()
        checked, done = 0.0, False
        self.rebuild_at = float("inf")       # no site written along the way
        self.skip_recheck = True             # nor the daily re-check, which would double the run: --recheck does it on its own
        while self.running:
            try:
                item = self.inbox.get(timeout=self.tick)
            except queue.Empty:
                item = None
            now = time.time()
            if item is not None and item[0] not in ("notice", "change"):
                item = ("notice", *item)
            if item is not None:
                last = now
            try:
                self.turn(now, item)
            except Exception:
                log.exception("this turn went wrong; the next begins")
            if now - checked >= 1:
                checked, done = now, self.covered() and any(line.state == "watching" for line in self.lines)
            if done and not self.parked and not self.walk and self.inbox.empty() and now - last > self.quiet_for:
                log.info("caught up in %d s: every script watched on its lines, nothing left to look into", now - started)
                return True
            if now - said >= 60:
                said = now
                once, twice, total, need = self.coverage()
                log.info("catching up: %s of %s on a line, %s on %d; %s; %d to look into", f"{once:,}", f"{total:,}", f"{twice:,}", need, ", ".join(
                    f"{line.server or 'no server'} {line.state} {line.done:,}" for line in self.lines), self.inbox.qsize() + len(self.parked))
            if now - started > self.once_limit:
                log.warning("not caught up after %d s: the site is written from what there is", now - started)
                return False
        return False

    def turn(self, now, item):
        """One turn of the loop: what came in, what is parked, the re-check, the tip, the site."""
        if item is not None:
            self.handle(*item)
        for scripthash, (due, tries, source, detail) in list(self.parked.items()):
            if due <= now:
                self.parked.pop(scripthash, None)
                self.inbox.put(("change", scripthash, source, detail, tries))
        if not self.skip_recheck:
            self.recheck(now)
        if now >= self.next_follow:
            self.next_follow = now + self.follow_every
            self.follow_tip()
        if self.nostr is not None and now >= self.next_beat:     # a heartbeat, while every watched output is subscribed on a line at least
            self.next_beat = now + nostr.HEARTBEAT
            once, twice, total, _ = self.coverage()
            if once >= total:
                if not self.beating:
                    log.info("every watched output is subscribed: a heartbeat on nostr every %d s from now", nostr.HEARTBEAT)
                self.beating = True
                self.nostr.heartbeat(self.chain.height(), total)
            else:
                if self.beating:
                    log.info("not every watched output is subscribed now (%d of %d): no heartbeat until they are", once, total)
                else:
                    log.info("subscribed: %d of %d on a line, %d on two; the heartbeat waits for all on one", once, total, twice)
                self.beating = False
        if self.dirty and not self.building.is_set() and now >= self.rebuild_at:
            self.rebuild()
        if self.rechecked and self.stop_when_rechecked:
            self.stop()

    def republish(self, seconds):
        """The spends recorded lately sent again, as each stands now: a page built before them hears of them at once."""
        since = int(time.time() - seconds)
        with self.lock:
            rows = self.db.execute("SELECT txid, vout, spend_txid, COALESCE(spend_height, 0) FROM outputs WHERE status = 'spent' "
                                   "AND spend_txid IS NOT NULL AND updated_at >= ? UNION ALL "
                                   "SELECT txid, vout, mempool_txid, 0 FROM outputs WHERE status = 'mempool' AND mempool_txid IS NOT NULL "
                                   "AND updated_at >= ?", (since, since)).fetchall()
        for row in rows:
            self.nostr.spend(*row)
        log.info("%d spend%s of the last %d h sent again on nostr", len(rows), "" if len(rows) == 1 else "s", seconds // 3600)

    def stop(self):
        self.running = False
        for line in self.lines:
            if line.feed is not None:
                line.feed.drop("the tracker stops")
        for spare in self.spares.values():
            spare.close()

    def rebuild(self, wait=False):
        """Write the site again from the record: at most once every 30 seconds, however much happens at once, and never two at once.

        It is written in a thread of its own, so that what the lines push
        goes on being handled meanwhile; what is recorded while it is being
        written is written next time.
        """
        self.dirty, self.rebuild_at = False, time.time() + self.rebuild_every
        if self.site is None:
            return
        self.building.set()
        if wait:
            return self.write_site()
        threading.Thread(target=self.write_site, daemon=True, name="the site").start()

    def write_site(self):
        """The site is written by build_site.py, in a process of its own: the code as it stands, not as it stood when the tracker started."""
        import subprocess
        done = subprocess.run([sys.executable, str(Path(__file__).resolve().parent / "build_site.py"), "--starting", str(self.starting_path),
                               "--tracker", str(self.db_path), "--site", str(self.site)], capture_output=True, text=True)
        if done.returncode:
            log.error("the site could not be rebuilt: %s", ((done.stderr.strip().splitlines() or ["?"])[-1])[:200])
            self.dirty = True               # tried again at the next turn, however often it takes
        else:
            log.info("the site is rebuilt: %s", (done.stdout.strip().splitlines() or [""])[-1])
        self.building.clear()

    def smoke(self):
        """One real recent spend through the four checks — the latest on record — and nothing else already known spent."""
        starting = sqlite3.connect(f"file:{self.starting_path}?mode=ro", uri=True)
        txid, vout, value, spend_txid, height, spend_time, spend_hash = starting.execute(
            "SELECT txid, vout, value, spend_txid, spend_height, spend_time, spend_hash FROM outputs "
            "WHERE status='spent' ORDER BY spend_height DESC LIMIT 1").fetchone()
        starting.close()
        print(f"{txid}:{vout}, {value / 1e8:,.2f} BTC, first spent in block {height} by {spend_txid}")
        self.follow_tip()
        (raw,), server = self.ask([("blockchain.transaction.get", (spend_txid,))])
        (branch,), server = self.ask([("blockchain.transaction.get_merkle", (spend_txid, height))], server)
        if not self.chain.on_record(height):
            print(f"the chain on record does not reach block {height}; nothing to check against")
            return 1
        header = self.chain.header(height)
        tx, has = proof.spends(raw, (txid, vout))
        root = proof.merkle_root(spend_txid, branch["pos"], branch["merkle"])
        print(f"asked of {server}:")
        print(f"1. the transaction has the output among its inputs: {has}" + ("" if tx == spend_txid else f", but it is {tx}, not the transaction asked for"))
        print(f"2. the merkle branch leads to the root of block {height}: {root == header.merkle}")
        print(f"3. block {height} names block {height - 1}: {header.prev == self.chain.header(height - 1).hash} "
              f"(the chain on record runs from the genesis block to {self.chain.height()}, each header naming the one before it)")
        print(f"4. the header meets its own target: {proof.meets(self.chain.raw(height))}")
        kept = proof.prove(raw, (txid, vout), branch, self.chain)
        print(f"all four hold; block time {kept['block_time']}"
              + (f", the block the old scan saw: {kept['block_hash'] == spend_hash}" if spend_hash else "")
              + f"; the starting data's block time agrees: {kept['block_time'] == spend_time}")
        return 0


def main():
    here = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--lines", type=int, default=TRACKER_LINES, help="lines to share the watchlist out over (default %(default)s)")
    parser.add_argument("--db", type=Path, default=here / "data" / "tracker.sqlite")
    parser.add_argument("--starting", type=Path, default=here / "data" / "starting.sqlite")
    parser.add_argument("--site", type=Path, default=here / "site", help="where the site is written as events happen")
    parser.add_argument("--no-site", action="store_true", help="write no site")
    parser.add_argument("--server", action="append", metavar="HOST:PORT",
                        help="a server that may be asked, best first; may be given more than once (default: several public ones)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="catch up and exit: every line subscribes the whole watchlist, what changed is "
                      "settled, and the site is written once at the end (some ten minutes on six lines)")
    mode.add_argument("--recheck", action="store_true", help="ask every watched script's history again, from the lines it is on, and exit")
    mode.add_argument("--smoke", action="store_true", help="one real recent spend through the four checks, and exit")
    parser.add_argument("--no-nostr", action="store_true", help="publish no spend events or heartbeats on nostr (they are sent only "
                        "when running until stopped)")
    parser.add_argument("--nostr-key", type=Path, default=here / "data" / "tracker-nostr.key", help="the tracker's nostr key, made if missing")
    mode.add_argument("--check-starting", action="store_true", help="the starting data's block times against the chain on record, and exit")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(threadName)s %(message)s", stream=sys.stdout)
    tracker = Tracker(args.db, args.starting, None if args.no_site or args.smoke or args.check_starting else args.site,
                      candidates=args.server or CANDIDATES, num_lines=args.lines)
    if args.smoke:
        raise SystemExit(tracker.smoke())
    if args.check_starting:
        checked, off = tracker.check_starting()
        raise SystemExit(1 if off else 0)
    if not (args.no_nostr or args.once or args.recheck):
        tracker.nostr = nostr.Publisher(nostr.load_key(args.nostr_key, make=True))
        log.info("on nostr as %s: spend events as they are recorded, and a heartbeat every %d s while every output is watched",
                 tracker.nostr.pubkey, nostr.HEARTBEAT)
        tracker.republish(3 * 86400)
    tracker.run(once=args.once, until_recheck=args.recheck)
    if args.once and not getattr(tracker, "caught_up", False):
        raise SystemExit(1)                  # the site is written, but from less than all there is


if __name__ == "__main__":
    main()
