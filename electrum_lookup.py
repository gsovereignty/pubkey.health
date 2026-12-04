#!/usr/bin/env python3
"""Ask Electrum indexers where the outputs of the snapshot were spent.

    python3 electrum_lookup.py                      # all of them, over the default servers
    python3 electrum_lookup.py --limit 500          # a trial on the first few
    python3 electrum_lookup.py --server host:port --server other.example:50002

The scan reads the chain itself, which takes days; indexers have read it
already, for what that is worth: the answers are theirs, and stay marked as
such. The questions are spread over several public servers (from the Electrum
client's own list; see DEFAULT_SERVERS), each with its certificate pinned on
first use and a pace of its own. A server that is behind the others, that
keeps asking to be asked more slowly, or that keeps dropping is left out, and
a request one server refuses is asked of the others.

For every tracked output this asks for the history of its script
(blockchain.scripthash.get_history): the funding transaction and everything
that touched the script after it. Where one transaction came after the
funding, that is read to see that it spends the output; where several did (a
script used more than once), the server's unspent list sorts out what is
still unspent, and for the rest the transactions are read: the one the scan's
own record names as the spend, where it names one that is in the script's
history, and the script's transactions above the scan's tip otherwise. Every
spend is seen in the spending transaction itself. The result is kept in
data/indexer.sqlite, apart from the scan's record; node_report.py holds the
two against each other, and as the scan goes on it either confirms the
indexer's answer or differs. At the end a sample of the histories is asked
again, and counted for how many come back the same.

The scripts of the outputs are read from the old block files when they are
at hand, and otherwise asked from the servers as well. Rerunning carries on
from what is already kept.
"""
import argparse
import hashlib
import itertools
import json
import logging
import sqlite3
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import btc
from electrum import Electrum, ElectrumError

DEFAULT_SERVERS = (      # from the Electrum client's list; each answered for pay-to-pubkey scripts on 2026-12-04
    "electrum.blockstream.info:50002",
    "electrum.bitaroo.net:50002",
    "bitcoin.aranguren.org:50002",
    "btc.electroncash.dk:60002",
    "smmalis37.ddns.net:50002",
    "tardis.bauerj.eu:50002",
    "blackie.c3-soft.com:57002",
)
GENESIS = "000000000019d6689c085ae165831e934ff763ae46a2a6c172b3f1b60a8ce26f"
BATCH = 20          # requests to a line: the most the strictest server's proxy takes
PAUSE = 1.0         # seconds between batches on each line; doubled whenever the server says this is too fast
TRIES = 12          # a dropped line is taken again, after a growing pause
DROP_AFTER = 3      # this many drops in a row, and the server is left out
PATIENCE = 3        # told to slow down this often with little done in between, and the server is left out
BEHIND = 24         # a server this many blocks short of the furthest one is left out: it is still catching up
TIMEOUT = 20        # seconds to reach a server, and to wait for its answer
CHECK = 2000        # histories asked again at the end, to count how many come back the same

log = logging.getLogger("electrum_lookup")

SCHEMA = """
CREATE TABLE IF NOT EXISTS scripts (      -- what to ask about, per tracked output
    txid TEXT NOT NULL, vout INTEGER NOT NULL, scripthash TEXT NOT NULL, PRIMARY KEY (txid, vout));
CREATE TABLE IF NOT EXISTS history (      -- the servers' answers, kept as they came, and which server gave each
    scripthash TEXT PRIMARY KEY, entries TEXT NOT NULL, fetched_at INTEGER NOT NULL, server TEXT);
CREATE TABLE IF NOT EXISTS unspent (
    scripthash TEXT PRIMARY KEY, outputs TEXT NOT NULL, fetched_at INTEGER NOT NULL, server TEXT);
CREATE TABLE IF NOT EXISTS again (        -- a sample of the histories, asked a second time
    scripthash TEXT PRIMARY KEY, entries TEXT NOT NULL, server TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS txs (          -- spending transactions looked at to settle an answer
    txid TEXT PRIMARY KEY, raw TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS answers (
    txid TEXT NOT NULL, vout INTEGER NOT NULL,
    status TEXT NOT NULL,                 -- spent | unspent | pending | unclear
    height INTEGER, spend_txid TEXT,
    how TEXT NOT NULL,                    -- what the answer rests on
    tip_height INTEGER NOT NULL, checked_at INTEGER NOT NULL,
    PRIMARY KEY (txid, vout));
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def scripthash(script):
    """What an Electrum server knows a script by: the sha256 of it, bytes reversed."""
    return hashlib.sha256(script).digest()[::-1].hex()


class Servers:
    """The servers asked: each with its pinned certificate, a pace of its own, and its standing.

    A line belongs to one server. A server that says this is too fast is
    obeyed on its own lines: the pause it names is waited out there, and the
    rate halves from then on. One that keeps saying so, keeps dropping, or is
    behind the others is left out, and its lines go to the rest. The
    certificates are kept in the lookup's database, by server.
    """

    tls = True

    def __init__(self, names, db, pause):
        self.lock = threading.Lock()
        kept = dict(db.execute("SELECT key, value FROM meta"))
        self.pins = json.loads(kept.get("certificates", "{}"))
        if "certificates" not in kept and kept.get("certificate"):
            self.pins[kept["server"]] = kept["certificate"]   # the first runs kept one, for one server
        self.pace = {name: {"pause": pause, "until": 0.0, "trips": 0, "done": 0, "drops": 0, "dead": None} for name in names}
        self.turn = itertools.cycle(names)
        self.versions, self.tips, self.hex = {}, {}, None

    def open(self, name):
        host, _, port = name.partition(":")
        return Electrum(host, int(port or 50002), fingerprint=self.pins.get(name), tls=self.tls, timeout=TIMEOUT)

    def live(self):
        """The servers still being asked."""
        with self.lock:
            return [name for name, state in self.pace.items() if not state["dead"]]

    def die(self, name, why):
        with self.lock:
            if not self.pace[name]["dead"]:
                self.pace[name]["dead"] = why
        log.warning("%s is left out: %s", name, why)

    def next(self):
        """The server for the next line: the one after the last taken, among those still answering."""
        for _ in self.pace:
            with self.lock:
                name = next(self.turn)
            if name in self.live():
                return name
        raise SystemExit("no server is still answering; run this again to carry on, or name others with --server")

    def check(self):
        """Reach every server: which chain it is on, how far along it is, what software it is."""
        def reach(name):
            line = self.open(name)
            try:
                features = line.one("server.features")        # opens the line, which asks server.version itself
                headers = line.one("blockchain.headers.subscribe")
                said = next((a.message for a in (line.version, features, headers) if isinstance(a, ElectrumError)), None)
                if said:
                    raise ConnectionError(f"it says: {said}"[:150])
                return line.version, features.get("genesis_hash"), headers["height"], headers["hex"][:160], line.fingerprint, None
            except (ConnectionError, ElectrumError, OSError, ValueError, KeyError, TypeError, AttributeError) as e:
                return None, None, None, None, None, f"{type(e).__name__}: {e}"[:170]
            finally:
                line.close()
        with ThreadPoolExecutor(max(1, len(self.pace))) as pool:
            reached = dict(zip(self.pace, pool.map(reach, self.pace)))
        best = max((tip for _, _, tip, _, _, _ in reached.values() if tip), default=0)
        for name, (version, genesis, tip, hex_, pin, why) in reached.items():
            if why:
                self.die(name, f"not reached ({why})")
            elif genesis != GENESIS:
                self.die(name, "not on main net")
            elif tip < best - BEHIND:
                self.die(name, f"{best - tip:,} blocks behind the furthest server")
            else:
                self.versions[name], self.tips[name], self.pins[name] = " ".join(map(str, version)), tip, pin
                self.hex = self.hex or hex_
        self.tip = max(self.tips.values(), default=0)

    def save(self, db):
        live = self.live()
        db.executemany("INSERT OR REPLACE INTO meta VALUES (?,?)", [
            ("server", ", ".join(live)), ("server_version", ", ".join(self.versions[n] for n in live)),
            ("servers", json.dumps([{"server": n, "version": self.versions[n], "tip": self.tips[n]} for n in live])),
            ("genesis", GENESIS), ("tip_height", str(self.tip)),
            ("tip_hash", btc.dsha256(bytes.fromhex(self.hex))[::-1].hex() if self.hex else ""),
            ("certificates", json.dumps(self.pins)), ("ran_at", str(int(time.time())))])
        db.commit()

    def answered(self, name):
        with self.lock:
            self.pace[name]["drops"], self.pace[name]["done"] = 0, self.pace[name]["done"] + BATCH

    def dropped(self, name):
        with self.lock:
            state = self.pace[name]
            state["drops"] += 1
            if state["drops"] >= DROP_AFTER and not state["dead"]:
                state["dead"] = "it keeps dropping"
                log.error("%s is left out: %s", name, state["dead"])

    def slowed(self, name, message):
        """The server named how long to wait: its lines wait, and go at half the rate from then on."""
        digits = "".join(itertools.takewhile(str.isdigit, message.lower().split("retry after")[1].lstrip(" :")))
        seconds = int(digits or 60)
        with self.lock:
            state = self.pace[name]
            state["trips"] = state["trips"] + 1 if state["done"] < 1000 else 1
            state["done"], state["pause"] = 0, state["pause"] * 2
            state["until"] = time.time() + seconds + 5
            log.warning("%s says: %s. Its lines wait %d s, then one batch every %.1f s", name, message.split(". ")[0], seconds, state["pause"])
            if state["trips"] >= PATIENCE:
                state["dead"] = "it keeps asking to slow down"
                log.error("%s is left out: %s", name, state["dead"])

    def others(self, name):
        """The servers still answering, other than `name`."""
        return [other for other in self.live() if other != name]


def fetch_lines(servers, calls, keep, connections):
    """`calls`, in batches of BATCH, over so many lines at once, spread over the servers; each batch goes to `keep` as it comes.

    A batch too large for a server is split in two. A request a server
    refuses on its own (one script's history running longer than it will
    tell) is asked of the others in turn, and kept as refused only if they
    all do.
    """
    local, lock, done = threading.local(), threading.Lock(), [0]

    def line():
        """This thread's line: (server, client). One whose server has been left out is traded for another's."""
        if getattr(local, "server", None) not in servers.live():
            if getattr(local, "client", None) is not None:
                local.client.close()
            local.server, local.client = servers.next(), None
        if local.client is None:
            local.client = servers.open(local.server)
        return local.server, local.client

    def elsewhere(server, call, error):
        """A request one server refused, asked of each of the others until one answers."""
        for other in servers.others(server):
            probe = servers.open(other)
            try:
                answer = probe.call([call])[0]
            except ElectrumError as e:
                if "retry after" in e.message.lower():
                    servers.slowed(other, e.message)
                continue
            except (ConnectionError, OSError):
                continue
            finally:
                probe.close()
            if not isinstance(answer, ElectrumError):
                log.info("%s answered what %s refused: %s", other, server, error.message)
                return answer
        return error

    def run(calls):
        """(calls, answers, server) for one batch, or that for two smaller ones."""
        for attempt in range(TRIES):
            server, client = line()
            wait = servers.pace[server]["until"] - time.time()
            if wait > 0:
                time.sleep(wait)
            try:
                answers = client.call(calls)
            except ElectrumError as e:
                if "retry after" in e.message.lower():
                    servers.slowed(server, e.message)
                elif len(calls) > 1:
                    half = len(calls) // 2
                    return [run(calls[:half]), run(calls[half:])]   # more at once than this server takes: two smaller batches
                else:
                    servers.answered(server)
                    return calls, [e], server
            except (ConnectionError, OSError) as e:   # OSError: a different certificate than the one pinned
                log.warning("%s: %s; try %d of %d", server, e, attempt + 1, TRIES)
                local.client = None
                servers.dropped(server)
                time.sleep(min(60, 2 ** attempt))
            else:
                servers.answered(server)
                time.sleep(servers.pace[server]["pause"])
                for i, answer in enumerate(answers):
                    if isinstance(answer, ElectrumError):
                        answers[i] = elsewhere(server, calls[i], answer)
                return calls, answers, server
        raise SystemExit("the servers keep dropping; run this again to carry on")

    batches = [calls[i:i + BATCH] for i in range(0, len(calls), BATCH)]
    with ThreadPoolExecutor(max(1, min(connections, len(batches)))) as pool:
        for parts in pool.map(run, batches):
            for batch, answers, server in (parts if isinstance(parts, list) else [parts]):
                keep(batch, answers, server)
                with lock:
                    done[0] += 1
                    if done[0] % 200 == 0:
                        log.info("%d of %d lines", done[0], len(batches))


def kept_rows(batch, answers):
    """Rows for one of the answer tables: the scripthash asked about, its answer as JSON, when.

    A request every server refused is kept as what they said. Anything else
    that is not a list of entries stops the run at once: a table must never
    hold something unlike an answer.
    """
    rows = []
    for (method, params), answer in zip(batch, answers):
        if isinstance(answer, ElectrumError):
            answer = {"error": answer.message}
        elif not isinstance(answer, list) or not all(isinstance(entry, dict) for entry in answer):
            raise SystemExit(f"{method} came back as {answer!r}, which is no answer; nothing kept of it"[:240])
        rows.append((params[0], json.dumps(answer), int(time.time())))
    return rows


def tx_rows(batch, answers):
    """Rows for the transaction table from a batch: a transaction no server would give is passed over, and said."""
    rows, refused = [], 0
    for (method, params), answer in zip(batch, answers):
        try:
            bytes.fromhex(answer)
            rows.append((params[0], answer))
        except (TypeError, ValueError):
            refused += 1
    if refused:
        log.warning("no server would give %d transaction(s) of one batch", refused)
    return rows


def spends(txs, txid, vout, tx_hash):
    """Does the transaction `tx_hash` have the output among its inputs?"""
    tx, _ = btc.parse_tx(txs[tx_hash], 0)
    return any(prev[::-1].hex() == txid and v == vout for prev, v in tx.inputs)


def scan_record(path):
    """(the scan's tip, the spending transaction its record names per output), or (0, {}) where there is no record."""
    if not path.exists():
        return 0, {}
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='spends'").fetchone():
            return 0, {}
        tip = db.execute("SELECT max(height) FROM blocks").fetchone()[0] or 0
        return tip, {(t, v): s for t, v, s in db.execute("SELECT txid, vout, spend_txid FROM spends")}
    finally:
        db.close()


def resolve(outpoint, entries, in_unspent, txs, seen_spends):
    """(status, height, spending txid, what it rests on) for one tracked output, or None for one that `used_again` settles.

    `entries` are the history items of its script after the funding. An
    output whose script was used more than once and that is in none of its
    unspent lists is not settled here.
    """
    txid, vout = outpoint
    if entries is None:    # no server would tell the script's history: its unspent list says what is unspent
        if in_unspent:
            return ("unspent", None, None, "in the server's unspent list, of a script whose history no server would tell")
        return ("unclear", None, None, "no server would tell the script's history, and the output is in no unspent list")
    if not entries:
        return ("unspent", None, None, "nothing touched the script after the funding")
    if len(entries) == 1:
        e = entries[0]
        return (("pending" if e["height"] <= 0 else "spent", e["height"] or None, e["tx_hash"], "seen in the spending transaction")
                if seen_spends(txs, txid, vout, e["tx_hash"]) else
                ("unspent", None, None, "the one transaction after the funding does not spend it"))
    if in_unspent:
        return ("unspent", None, None, "in the server's unspent list")
    return None


def used_again(outpoint, entries, pointed, above, txs):
    """(status, height, spending txid, what it rests on) for an output of a script used again that is in no unspent list.

    `pointed` is the transaction the scan's record names as the spend, where
    the script's history lists it; `above` are the script's transactions
    above the scan's tip, or in the mempool. Each is read, and the first that
    has the output among its inputs settles the answer.
    """
    txid, vout = outpoint
    candidates = ([(pointed, "seen in the spending transaction, which the scan's record named")] if pointed else []) + [
        (tx_hash, "seen in a transaction of the script above the scan's tip") for tx_hash in above]
    for tx_hash, how in candidates:
        if tx_hash in txs and spends(txs, txid, vout, tx_hash):
            height = next(e["height"] for e in entries if e["tx_hash"] == tx_hash)
            return ("pending" if height <= 0 else "spent", height or None, tx_hash, how)
    if pointed and pointed in txs:
        return ("unclear", None, None, "the scan's record names a transaction that does not spend it")
    return ("unclear", None, None, "in no unspent list, and nothing the script did above the scan's tip spends it" if above
            else "in no unspent list, and nothing of the script is above the scan's tip to read")


def same_history(first, second):
    """Is the first answer the beginning of the second? A history only grows, with new blocks."""
    first, second = json.loads(first), json.loads(second)
    if isinstance(first, dict) or isinstance(second, dict):
        return first == second
    shape = lambda entries: sorted(json.dumps(e, sort_keys=True) for e in entries)  # noqa: E731
    return shape(first) == shape(second)[:len(first)]


def crosscheck(servers, db, size, connections):
    """Ask a sample of the histories a second time, and count what comes back the same: from another server, and from the same one."""
    sample = db.execute("SELECT scripthash, entries, server FROM history ORDER BY RANDOM() LIMIT ?", (size,)).fetchall()
    if not sample:
        return None

    def keep(batch, answers, server):
        db.executemany("INSERT OR REPLACE INTO again VALUES (?,?,?)", [row[:2] + (server,) for row in kept_rows(batch, answers)])
        db.commit()

    db.execute("DELETE FROM again")
    db.commit()
    fetch_lines(servers, [("blockchain.scripthash.get_history", (h,)) for h, _, _ in sample], keep, connections)
    counted, differed = Counter(), []
    for scripthash, entries, first in sample:
        row = db.execute("SELECT entries, server FROM again WHERE scripthash=?", (scripthash,)).fetchone()
        if row is None:
            counted["not answered"] += 1
        elif not same_history(entries, row[0]):
            differed.append(scripthash)
        else:     # the first runs asked one server and kept no name with the answers
            counted["another server" if row[1] != (first or DEFAULT_SERVERS[0]) else "the same server"] += 1
    return {"asked": len(sample), **counted, "differed": differed}


def main():
    here = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--server", action="append", metavar="HOST:PORT",
                        help="a server to ask; may be given more than once (default: several public ones, see DEFAULT_SERVERS)")
    parser.add_argument("--db", type=Path, default=here / "data" / "indexer.sqlite")
    parser.add_argument("--snapshot", type=Path, default=here / "data" / "utxo_set.sqlite")
    parser.add_argument("--blocks-dir", type=Path, default=Path("/private/tmp/sleeping-coins-bootstrap.pxqgnU/node/blocks"),
                        help="the old block files, for the scripts of the outputs; asked from the servers if missing")
    parser.add_argument("--scan-db", type=Path, default=here / "data" / "spends.sqlite",
                        help="the scan's own record: how far it has got, and which transaction it saw spend an output")
    parser.add_argument("--limit", type=int, help="only the first so many outputs")
    parser.add_argument("--connections", type=int, default=0, help="lines open at once (default: one per server)")
    parser.add_argument("--pause", type=float, default=PAUSE, help="seconds between batches on each line; doubled per server that says it is too fast")
    parser.add_argument("--check", type=int, default=CHECK, help="histories asked again at the end; 0 for none")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)

    snapshot = sqlite3.connect(f"file:{args.snapshot}?mode=ro", uri=True)
    rows = snapshot.execute("SELECT txid, vout, height, script_type FROM utxos ORDER BY txid, vout"
                            + (f" LIMIT {args.limit}" if args.limit else "")).fetchall()
    snapshot.close()
    db = sqlite3.connect(args.db)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    for table in ("history", "unspent"):     # the first runs kept no server with the answers
        if "server" not in [column[1] for column in db.execute(f"PRAGMA table_info({table})")]:
            db.execute(f"ALTER TABLE {table} ADD COLUMN server TEXT")
    db.commit()
    started = time.time()

    # who is answering, and from where
    servers = Servers(args.server or list(DEFAULT_SERVERS), db, args.pause)
    servers.check()
    if not servers.live():
        raise SystemExit("none of the servers can be asked; name others with --server host:port")
    servers.save(db)
    connections = args.connections or len(servers.live())
    log.info("%d server(s) answering, as of block %d: %d outputs to ask about", len(servers.live()), servers.tip, len(rows))

    # what to ask: the script of every output
    scripts = {(t, v): s for t, v, s in db.execute("SELECT txid, vout, scripthash FROM scripts")}
    wanted = {(t, v) for t, v, _, _ in rows} - scripts.keys()
    if wanted and args.blocks_dir.exists():
        import mint_pre2011     # the node side's: needed only to read the old block files
        pending, found, t0 = {t for t, _ in wanted}, {}, time.time()
        for raw in mint_pre2011.load_chain(args.blocks_dir):
            for tx in btc.parse_block(raw).txs:
                if tx.txid in pending:
                    found.update({(tx.txid, vout): scripthash(script) for vout, (_, script) in enumerate(tx.outputs)
                                  if (tx.txid, vout) in wanted})
                    pending.discard(tx.txid)
            if not pending:
                break
        db.executemany("INSERT OR REPLACE INTO scripts VALUES (?,?,?)", [(t, v, s) for (t, v), s in found.items()])
        db.commit()
        scripts.update(found)
        log.info("%d scripts read from the old block files in %d s", len(found), time.time() - t0)
    missing = wanted - scripts.keys()
    if missing:  # no old block files at hand: the funding transactions come from the servers too
        raws = {}
        fetch_lines(servers, [("blockchain.transaction.get", (t,)) for t in sorted({t for t, _ in missing})],
                    lambda batch, answers, server: raws.update({batch[i][1][0]: answers[i] for i in range(len(batch))}), connections)
        for txid, vout in missing:
            tx, _ = btc.parse_tx(bytes.fromhex(raws[txid]), 0)
            scripts[(txid, vout)] = scripthash(tx.outputs[vout][1])
        db.executemany("INSERT OR REPLACE INTO scripts VALUES (?,?,?)", [(t, v, scripts[(t, v)]) for t, v in missing])
        db.commit()
        log.info("%d scripts asked from the servers", len(missing))
    hashes = sorted({scripts[(t, v)] for t, v, _, _ in rows})

    def keep(table):
        def work(batch, answers, server):
            db.executemany(f"INSERT OR REPLACE INTO {table} VALUES (?,?,?,?)", [row + (server,) for row in kept_rows(batch, answers)])
            db.commit()
        return work

    def todo_for(table, column, asked):
        """Of `asked`, those with no answer kept, or only a refusal: another server may tell."""
        wanted = []
        for h in asked:
            row = db.execute(f"SELECT {column} FROM {table} WHERE scripthash=?", (h,)).fetchone()
            if row is None or isinstance(json.loads(row[0]), dict):
                wanted.append(h)
        return wanted

    # the history of every script
    todo = todo_for("history", "entries", hashes)
    log.info("%d distinct scripts; history to fetch for %d", len(hashes), len(todo))
    fetch_lines(servers, [("blockchain.scripthash.get_history", (h,)) for h in todo], keep("history"), connections)
    history = {h: json.loads(e) for h, e in db.execute("SELECT scripthash, entries FROM history")}

    # what came after the funding of each output; None where no server would tell (the script's history is too long)
    later = {}
    for txid, vout, created, _ in rows:
        entries = history[scripts[(txid, vout)]]
        later[(txid, vout)] = None if isinstance(entries, dict) else [
            e for e in entries if e["tx_hash"] != txid and (e["height"] > created or e["height"] <= 0)]
    ones = [o for o in later if later[o] and len(later[o]) == 1]
    many = {scripts[o] for o in later if later[o] is None or len(later[o]) > 1}
    lengthy = {scripts[o] for o in later if later[o] is None}
    log.info("%d outputs with one transaction after the funding, %d whose script was used again, %d scripts whose history no server "
             "would tell", len(ones), len(many) - len(lengthy), len(lengthy))

    def keep_txs(batch, answers, server):
        db.executemany("INSERT OR REPLACE INTO txs VALUES (?,?)", tx_rows(batch, answers))
        db.commit()

    def have(transaction_ids):
        todo = sorted(set(transaction_ids) - {t for (t,) in db.execute("SELECT txid FROM txs")})
        if todo:
            fetch_lines(servers, [("blockchain.transaction.get", (t,)) for t in todo], keep_txs, connections)

    # one transaction after the funding: that one, looked at
    have(later[o][0]["tx_hash"] for o in ones)

    # a script used again, or one with a history no server would tell: its unspent list says what is unspent...
    todo = todo_for("unspent", "outputs", sorted(many))
    fetch_lines(servers, [("blockchain.scripthash.listunspent", (h,)) for h in todo], keep("unspent"), connections)
    unspent = {h: set() if isinstance(json.loads(o), dict) else {(u["tx_hash"], u["tx_pos"]) for u in json.loads(o)}
               for h, o in db.execute("SELECT scripthash, outputs FROM unspent")}

    def still_unspent(outpoint):     # no list is asked for a script touched only once: what came after it was read
        return outpoint in unspent.get(scripts[outpoint], ())

    # ...and for the rest the spending transaction is read from the servers: the one the scan's record names, where it names one
    # that is in the script's history; where the scan has not seen the output spent, the script's transactions above its tip
    scan_tip, scan_spends = scan_record(args.scan_db)
    again = [o for o in later if (later[o] is None or len(later[o]) > 1) and not still_unspent(o)]
    pointed = {o: scan_spends[o] for o in again if scan_spends.get(o) in {e["tx_hash"] for e in later[o] or []}}
    above = {o: sorted({e["tx_hash"] for e in later[o] or [] if e["height"] > scan_tip or e["height"] <= 0}) for o in again if o not in pointed}
    log.info("%d outputs of a script used again are in no unspent list: for %d the scan's record (to block %d) names the spending "
             "transaction; for %d the script's transactions above that are read", len(again), len(pointed), scan_tip, len(above))
    have(pointed.values())
    have(txid for ids in above.values() for txid in ids)
    txs = {t: bytes.fromhex(raw) for t, raw in db.execute("SELECT txid, raw FROM txs")}

    answers = []
    for o in later:
        verdict = (resolve(o, later[o], still_unspent(o), txs, spends)
                   or used_again(o, later[o], pointed.get(o), above.get(o, []), txs))
        answers.append(o + verdict + (servers.tip, int(time.time())))
    db.executemany("INSERT OR REPLACE INTO answers VALUES (?,?,?,?,?,?,?,?)", answers)
    db.commit()

    checked = crosscheck(servers, db, args.check, connections) if args.check else None
    if checked:
        db.execute("INSERT OR REPLACE INTO meta VALUES ('crosscheck', ?)", (json.dumps(checked),))
        db.commit()

    print(f"{', '.join(servers.live())}, as of block {servers.tip:,}:")
    by_status = Counter(a[2] for a in answers)
    for status in ("spent", "unspent", "pending", "unclear"):
        if by_status[status]:
            print(f"  {status:8} {by_status[status]:>7,}")
    for how, n in Counter(a[5] for a in answers).most_common():
        print(f"      {n:>7,} resting on: {how}")
    print(f"  {len(txs)} transactions read to see the spends in them; {time.time() - started:.0f} s in all; kept in {args.db}")
    if checked:
        same = lambda key: f"{checked.get(key, 0):,}"  # noqa: E731
        print(f"  asked again: {checked['asked']:,} histories: {same('another server')} the same from another server, "
              f"{same('the same server')} the same from the one that answered first"
              + (f"; {len(checked['differed']):,} DIFFER" if checked["differed"] else ""))
        for one in checked["differed"][:10]:
            print(f"      DIFFERS {one}")
    raise SystemExit(1 if by_status["unclear"] else 0)


if __name__ == "__main__":
    main()
