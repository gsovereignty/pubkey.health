#!/usr/bin/env python3
"""Tests for the tracker, run offline against stand-in Electrum servers.

    python3 test_tracker.py

fake_electrum.py stands in for the servers: two or three on the loopback,
sharing a small chain mined on the spot, with real merkle roots and proof
of work, so that the tracker's four checks are exercised for real. A
change is pushed the way a server pushes it, a line is dropped, a server
asks to be left alone, and the chain is reorganised, without waiting for
any of it to happen. The starting file each test runs on is made from that
world, with one output already spent from the start, which must never be
asked about.
"""
import base64
import json
import logging
from html.parser import HTMLParser
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from pathlib import Path

import build_site
import btc
import fake_electrum
import proof
import tracker as tracker_module
from electrum_lookup import scripthash
from fake_electrum import BASE_TIME, LIMIT, World, make_tx, merkle_branch, merkle_root, start
from starting_data import SCHEMA as STARTING

RIGS = []


NOTICE = "Your request rate exceeds the current limit for unauthenticated users, retry after 30 seconds. " \
         "To maintain uninterrupted access, get your API key."      # as a proxy says it


def eventually(probe, what, timeout=30):
    until = time.time() + timeout
    while time.time() < until:
        value = probe()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError(f"not within {timeout} s: {what}")


class Rig:
    """A stand-in world with a few outputs, a starting file made from it, and trackers over both."""

    def __init__(self, tmp):
        self.tmp, self.servers = Path(tmp), []
        RIGS.append(self)
        self.world = World()
        self.keys = [bytes([2]) + bytes([i + 1]) * 32 + b"\xac" for i in range(8)]     # pay-to-pubkey scripts
        funding = [self.world.add(make_tx([(f"{i + 1:064x}", 0)], [(50 * 10 ** 8, key)])) for i, key in enumerate(self.keys)]
        self.world.mine(funding, announce=False)            # block 1 makes them all
        self.outputs = [(t, 0) for t in funding[:3]]        # three to watch
        self.known = (funding[3], 0, self.world.add(make_tx([(funding[3], 0)], [(49 * 10 ** 8, b"\x51")])))
        self.world.mine([self.known[2]], announce=False)    # block 2: a spend known from the start
        self.world.mine(announce=False)
        self.world.mine(announce=False)                     # blocks 3 and 4
        self.hashes = [scripthash(key) for key in self.keys]
        self.starting = self.tmp / "starting.sqlite"
        db = sqlite3.connect(self.starting)
        db.executescript(STARTING)
        db.executemany("INSERT INTO outputs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", [
            (t, v, f"address{i}", 50 * 10 ** 8, 1, BASE_TIME + 600, "unspent", None, None, None, None, "none", self.hashes[i], 0)
            for i, (t, v) in enumerate(self.outputs)]
            + [(self.known[0], 0, "known", 50 * 10 ** 8, 1, BASE_TIME + 600, "spent", self.known[2], 2, BASE_TIME + 1200,
                btc.dsha256(self.world.headers[2])[::-1].hex(), "scan", self.hashes[3], 1)])
        db.execute("INSERT INTO meta VALUES ('as_of_block', '4')")
        db.commit()
        db.close()

    def serve(self, *configs):
        """As many stand-in servers as `configs`, each with its config: the servers."""
        self.servers += [start(self.world, f"s{i}", **config)[1] for i, config in enumerate(configs)]
        return self.servers

    def tracker(self, site=None, servers=None, lines=2):
        """A tracker over this world, quick about its pauses; writing the site into `site` where one is given."""
        t = tracker_module.Tracker(self.tmp / "tracker.sqlite", self.starting, site=site, candidates=[s.name for s in servers or self.servers],
                                   pause=0.01, genesis=self.world.genesis, limit=LIMIT, num_lines=lines)
        t.tls, t.tick, t.retry, t.ping_every, t.disputed, t.wait, t.rebuild_every = False, 0.02, 0.05, 0.3, (0.1, 0.2, 0.3), 5, 0.2
        self.running = t
        return t

    def run(self, t, **options):
        self.thread = threading.Thread(target=t.run, kwargs=options, daemon=True)
        self.thread.start()

    def watching(self, t, lines=None):
        """Once the lines are open and each has subscribed the whole watchlist, and the chain on record reaches the tip."""
        lines = t.lines if lines is None else lines
        eventually(lambda: t.chain.height() == len(self.world.headers) - 1, "the chain on record at the tip")
        return eventually(lambda: all(line.state == "watching" and line.done >= len(t.watch) for line in lines), "the lines watching")

    def spend(self, outpoint):
        """A made-up transaction spending `outpoint`, to the mempool: its id."""
        return self.world.add(make_tx([outpoint], [(49 * 10 ** 8, self.keys[7])]))

    def script_of(self, outpoint):
        return self.hashes[self.outputs.index(outpoint)]

    def asked(self):
        return [(server, method, params) for server in self.servers for method, params in server.asked]

    def read(self, sql, *values):
        db = sqlite3.connect(f"file:{self.tmp / 'tracker.sqlite'}?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in db.execute(sql, values)]
        finally:
            db.close()

    def events(self, *kinds):
        return [e for e in self.read("SELECT * FROM events ORDER BY id") if not kinds or e["kind"] in kinds]

    def row(self, outpoint):
        return self.read("SELECT status, mempool_txid, spend_txid, spend_height, watched FROM outputs WHERE txid=? AND vout=?", *outpoint)[0]

    def state(self, outpoint):
        return tuple(self.row(outpoint).values())

    def close(self):
        if getattr(self, "running", None):
            self.running.stop()
        for server in self.servers:
            server.shutdown()
            server.server_close()


def self_signed(tmp):
    """A certificate of its own and its key, signed by nobody: the two files."""
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", f"{tmp}/key.pem", "-out", f"{tmp}/cert.pem",
                    "-days", "1", "-subj", "/CN=127.0.0.1"], check=True, capture_output=True)
    return f"{tmp}/cert.pem", f"{tmp}/key.pem"


def broken(header):          # does not name the block before it
    return header[:4] + bytes(range(32)) + header[36:]


def short(header):           # claims a target it falls short of
    return header[:72] + (0x1D000001).to_bytes(4, "little") + header[76:]


def test_proof():
    """The checks on their own: the compact form of a target, the rule for a new one, a merkle branch, a header's own target."""
    assert proof.compact(proof.target(0x1D00FFFF)) == 0x1D00FFFF and proof.target(0x207FFFFF) == 0x7FFFFF << 232
    assert proof.compact(proof.target(0x1B04864C)) == 0x1B04864C
    assert proof.prescribed(1, 0x207FFFFF, 0, 0) == proof.LIMIT                     # blocks 1 to 2015 carry the limit
    assert proof.prescribed(2015, 0x1D00FFFF, 0, 0) == 0x1D00FFFF
    assert proof.prescribed(4032, 0x1D00FFFF, 0, 14 * 86400) == 0x1D00FFFF         # a fortnight: as it was
    assert proof.target(proof.prescribed(4032, 0x1D00FFFF, 0, 7 * 86400)) == proof.target(0x1D00FFFF) // 2    # a week: twice as hard
    assert proof.target(proof.prescribed(2016, 0x1D00FFFF, 0, 56 * 86400)) == proof.target(0x1D00FFFF)         # four fortnights: never past the limit
    assert proof.target(proof.prescribed(2016, 0x1D00FFFF, 0, 0)) == proof.target(0x1D00FFFF) // 4             # next to no time: a quarter of it
    assert proof.prescribed(5000, 0x1AFFFFFF, 0, 0) == 0x1AFFFFFF                  # between adjustments: the block before's
    genesis = bytes.fromhex("01000000" + "00" * 32 + "3ba3edfd7a7b12b27ac72c3e67768f617fc81bc3888a51323a9fb8aa4b1e5e4a"
                            + "29ab5f49" + "ffff001d" + "1dac2b7c")
    assert proof.read_header(genesis).hash == proof.GENESIS and proof.meets(genesis) and not proof.meets(short(genesis))
    ids = [f"{i:064x}" for i in range(1, 4)]
    for pos in range(3):
        assert proof.merkle_root(ids[pos], pos, merkle_branch(ids, pos)) == merkle_root(ids)[::-1].hex()
    wrong = merkle_branch(ids, 0)[:1] + ["00" * 32]                                 # leads elsewhere: prove holds it against the header
    assert proof.merkle_root(ids[0], 0, wrong) != merkle_root(ids)[::-1].hex()
    try:
        proof.merkle_root(ids[0], 4, merkle_branch(ids, 0))
        raise AssertionError("a branch too short was taken")
    except proof.ProofError as e:
        assert "too short" in str(e)
    tx = make_tx([(ids[0], 0)], [(50, b"\x51")])
    txid = btc.parse_tx(tx, 0)[0].txid
    assert proof.spends(tx.hex(), (ids[0], 0)) == (txid, True) and not proof.spends(tx.hex(), (ids[1], 0))[1]
    try:
        proof.spends(tx.hex()[:-8], (ids[0], 0))
        raise AssertionError("a transaction with bytes missing was taken")
    except proof.ProofError:
        pass


def test_change(tmp):
    """A change pushed by a server becomes a verified event, in the mempool first and then in a block; nothing already known spent is asked about."""
    rig = Rig(tmp)
    a, b, c = rig.serve({}, {}, {})
    t = rig.tracker()
    rig.run(t)
    rig.watching(t)
    assert [line.server for line in t.lines] == [a.name, b.name]
    for i in range(3):        # the first sweep: every watched script's history, asked once, and not of the servers holding the lines
        asked = [s for s, m, p in rig.asked() if m == "blockchain.scripthash.get_history" and p[0] == rig.hashes[i]]
        assert asked == [c], rig.asked()
    assert t.check_starting() == (1, 0)
    o = rig.outputs[0]
    spend = rig.spend(o)
    rig.world.push_status(rig.script_of(o))
    eventually(lambda: rig.events("mempool"), "the mempool event")
    [event] = rig.events("mempool")
    assert (event["txid"], event["vout"], event["spend_txid"], event["height"], event["source"]) == (*o, spend, None, "push")
    assert rig.state(o) == ("mempool", spend, None, None, 1)
    height = rig.world.mine([spend])
    eventually(lambda: rig.events("confirmed"), "the confirmed event")
    [event] = rig.events("confirmed")
    assert (event["txid"], event["vout"], event["spend_txid"], event["height"], event["source"]) == (*o, spend, height, "push")
    assert "first seen in the mempool" in event["note"] and a.name in event["servers"] and b.name in event["servers"]
    assert rig.state(o) == ("spent", None, spend, height, 0) and t.chain.height() == height and rig.script_of(o) not in t.watch
    kept = json.loads(event["proof"])
    assert proof.prove(kept["tx"], o, kept, t.chain)["block_hash"] == event["block_hash"]      # what it rests on holds on its own
    assert event["block_hash"] == btc.dsha256(rig.world.headers[height])[::-1].hex()
    time.sleep(0.2)
    assert not [x for x in rig.asked() if rig.hashes[3] in x[2] or rig.known[2] in x[2]], "an output known spent from the start was asked about"


def test_wrong_merkle(tmp):
    """A merkle branch that does not lead to the block's root is rejected: the spend is flagged and not published; sound again, the re-check settles it."""
    wrong = lambda answer: dict(answer, merkle=["00" * 32] * len(answer["merkle"]))  # noqa: E731
    rig = Rig(tmp)
    rig.serve({"merkle": wrong}, {"merkle": wrong}, {"merkle": wrong})
    t = rig.tracker()
    rig.run(t)
    rig.watching(t)
    o = rig.outputs[1]
    spend = rig.spend(o)
    height = rig.world.mine([spend])
    eventually(lambda: rig.events("flagged"), "the flag")
    [flag] = rig.events("flagged")
    assert "merkle branch" in flag["note"] and not rig.events("confirmed") and rig.state(o)[0] == "flagged"
    assert t.chain.height() == height                 # the block itself is sound and on record: only the branch was wrong
    for server in rig.servers:
        server.config.pop("merkle")
    t.put("recheck_at", "0")
    eventually(lambda: rig.events("confirmed"), "confirmed once the branches are sound")
    assert rig.state(o) == ("spent", None, spend, height, 0) and rig.events("confirmed")[0]["source"] == "recheck"


def test_bad_header(tmp, fault, words):
    """A block whose header does not name the one before it, or falls short of its target, is not taken on record, and a spend said to be in it
    is flagged and not published; the block as mined, and it is."""
    rig = Rig(tmp)
    a, b, c = rig.serve({}, {}, {})
    t = rig.tracker()
    rig.run(t)
    rig.watching(t)
    o = rig.outputs[2]
    height = rig.world.mine([rig.spend(o)], announce=False)
    good = rig.world.headers[-1]
    rig.world.headers[-1] = fault(good)
    for server in rig.servers:
        server.config["headers"] = lambda start, raws: [fault(h) if h == good else h for h in raws]
    rig.world.push_header()
    rig.world.push_status(rig.script_of(o))
    eventually(lambda: rig.events("flagged"), "the flag")
    assert words in rig.events("flagged")[0]["note"] and not rig.events("confirmed")
    assert t.chain.height() == height - 1 and rig.state(o)[0] == "flagged"
    assert not any(t.left(server.name) for server in (a, b, c)), "one bad block is no server's fault twice"
    rig.world.headers[-1] = good
    for server in rig.servers:
        server.config.pop("headers")
    rig.world.push_header()
    rig.world.push_status(rig.script_of(o))
    eventually(lambda: rig.events("confirmed"), "confirmed once the block is as mined")
    assert t.chain.height() == height and rig.state(o)[0] == "spent" and not t.left(a.name)


def test_reorg(tmp):
    """A reorganisation reverts a confirmed event and puts the output back on the watchlist, watched on both lines again; mined once more, it is
    confirmed once more."""
    rig = Rig(tmp)
    rig.serve({}, {}, {})
    t = rig.tracker()
    rig.run(t)
    rig.watching(t)
    o = rig.outputs[0]
    spend = rig.spend(o)
    height = rig.world.mine([spend])
    eventually(lambda: rig.events("confirmed"), "the confirmed event")
    [first] = rig.events("confirmed")
    assert rig.script_of(o) not in t.watch
    rig.world.reorganise(height - 1)                 # the block with the spend leaves the chain; another is mined without it
    eventually(lambda: rig.events("reverted"), "the reverted event")
    assert rig.state(o) == ("unspent", None, None, None, 1) and t.chain.height() == height
    assert t.chain.header(height).hash != first["block_hash"] and rig.script_of(o) in t.watch
    eventually(lambda: all(any(rig.script_of(o) in client.subs for client in server.clients) for server in rig.servers[:2]),
               "subscribed again on both lines")
    rig.world.add(rig.world.txs[spend])              # back in the mempool
    again = rig.world.mine([spend])                  # and in the new block
    eventually(lambda: len(rig.events("confirmed")) == 2, "confirmed again")
    assert rig.state(o) == ("spent", None, spend, again, 0) and len(rig.events("reverted")) == 1


def test_missed_while_down(tmp):
    """A change that came while the tracker was down is found at the next start from the status the subscription returns, and only that script is
    asked about."""
    rig = Rig(tmp)
    rig.serve({}, {}, {})
    first = rig.tracker()
    rig.run(first)
    rig.watching(first)
    o = rig.outputs[1]
    first.stop()
    time.sleep(0.3)
    height = rig.world.mine([rig.spend(o)])          # pushed to nobody
    for server in rig.servers:
        server.asked.clear()
    second = rig.tracker()
    rig.run(second)
    rig.watching(second)
    eventually(lambda: rig.events("confirmed"), "the confirmed event")
    [event] = rig.events("confirmed")
    assert (event["source"], event["height"]) == ("subscribe", height) and rig.state(o)[0] == "spent"
    histories = Counter(p[0] for _, m, p in rig.asked() if m == "blockchain.scripthash.get_history")
    assert set(histories) == {rig.script_of(o)} and 1 <= histories[rig.script_of(o)] <= 2, histories   # the one that changed, of each line up, and none other
    assert not rig.events("sweep") and second.chain.height() == height


def test_shared_out(tmp):
    """On three lines the watchlist is shared out: each script on two of them, no line with all of it, and a change found by each script's two;
    a server new to every script, at the next start, finds the spend made while nothing watched from what the others said before."""
    rig = Rig(tmp)
    a, b, c, d = rig.serve({}, {}, {}, {})
    first = rig.tracker(servers=[a, b, c], lines=3)
    first.batch = 1                                             # a script at a time: three scripts are enough to share out
    rig.run(first)
    eventually(lambda: first.covered() and all(line.state == "watching" for line in first.lines), "every script on two lines")
    on = {h: [line.server for line in first.lines if h in line.mine] for h in first.watch}
    assert all(len(servers) == 2 for servers in on.values()), on
    done = [line.done for line in first.lines]
    assert sum(done) == 2 * len(first.watch) and not all(n == len(first.watch) for n in done), done   # shared, not all on every line
    o = rig.outputs[0]
    spend = rig.spend(o)
    rig.world.push_status(rig.script_of(o))
    eventually(lambda: rig.events("mempool"), "the mempool event")
    [event] = rig.events("mempool")
    assert sorted(event["servers"].split(", ")) == sorted(on[rig.script_of(o)]), (event["servers"], on)
    first.stop()
    time.sleep(0.3)
    o = rig.outputs[1]
    height = rig.world.mine([rig.spend(o)], announce=False)     # pushed to nobody
    second = rig.tracker(servers=[d], lines=1)                  # a server that has never been asked about anything
    rig.run(second)
    rig.watching(second)
    eventually(lambda: [e for e in rig.events("confirmed") if e["txid"] == o[0]], "the confirmed event")
    [event] = [e for e in rig.events("confirmed") if e["txid"] == o[0]]
    assert (event["source"], event["height"]) == ("subscribe", height) and rig.state(o)[0] == "spent"


def test_once(tmp):
    """--once catches up before it goes: it waits for every line to subscribe the whole watchlist, however slowly, settles the spend made while
    nothing watched, writes the site once, and returns."""
    rig = Rig(tmp)
    rig.serve({}, {}, {})
    o = rig.outputs[2]
    height = rig.world.mine([rig.spend(o)], announce=False)     # while nothing watched
    site = rig.tmp / "site"
    t = rig.tracker(site=site)
    t.pause = 3                                  # a line pauses this long after its batch: longer than the queue stays quiet
    seen = []
    stop = t.stop
    t.stop = lambda: (seen.append([(line.state, line.done) for line in t.lines]), stop())[1]
    rig.run(t, once=True)
    rig.thread.join(60)
    assert not rig.thread.is_alive(), "--once did not return"
    assert seen and all(state == "watching" and done >= len(t.watch) for state, done in seen[0]), seen
    [event] = rig.events("confirmed")
    assert event["height"] == height and rig.state(o)[0] == "spent"
    assert (site / "index.html").exists()


def test_quiet_line(tmp):
    """A line on which nothing is pushed stays open: the socket's timeout passing is not a lost line, and nothing is subscribed twice.

    Over TLS, as the public servers speak: on a TLS socket a read that ran
    out of time used to leave the line unusable, and the whole watchlist
    was subscribed again every minute.
    """
    rig = Rig(tmp)
    cert = self_signed(tmp)
    rig.serve({"tls": cert}, {"tls": cert}, {"tls": cert})
    t = rig.tracker()
    t.tls = True
    t.wait = 0.5                              # the socket's own timeout, which a quiet line runs into twice a second
    rig.run(t)
    rig.watching(t)
    feeds = [line.feed for line in t.lines]
    asked = [len(server.asked_for("blockchain.scripthash.subscribe")) for server in rig.servers[:2]]
    time.sleep(2.5)
    assert [line.feed for line in t.lines] == feeds and all(feed.down is None for feed in feeds), "a quiet line was taken for lost"
    assert [len(server.asked_for("blockchain.scripthash.subscribe")) for server in rig.servers[:2]] == asked, "a standing line was told again what to watch"
    assert not rig.events()
    rig.spend(rig.outputs[0])
    rig.world.push_status(rig.script_of(rig.outputs[0]))
    eventually(lambda: rig.events("mempool"), "the mempool event: the quiet line still hears")


def test_dropped_line(tmp):
    """A line dropped in service is reopened and its subscriptions restored, with nothing made of it; a server that cannot be opened is traded for
    the next one."""
    rig = Rig(tmp)
    a, b, c = rig.serve({}, {}, {})
    t = rig.tracker()
    rig.run(t)
    rig.watching(t)
    line, was = t.lines[0], t.lines[0].feed
    a.disconnect()
    eventually(lambda: line.state == "watching" and line.feed is not was, "the line reopened")
    assert line.done == len(t.watch) and any(rig.hashes[1] in client.subs for client in a.clients) and not rig.events()
    noted = len(a.asked)
    a.config["drop"] = True
    a.disconnect()
    eventually(lambda: t.left(a.name) and t.line_servers[0] == c.name, "traded for the third server")
    rig.watching(t, [line])
    assert t.left_out[a.name] - time.time() > 3000 and not [x for x in a.asked[noted:] if x[0] == "blockchain.scripthash.subscribe"]
    assert [line.server for line in t.lines] == [c.name, b.name] and not rig.events()


def test_silent_line(tmp):
    """A server that stops answering, so that a ping on a standing line goes unanswered, costs the line and not the thread that holds it: the line
    is opened again, and watches as before."""
    rig = Rig(tmp)
    a, b, c = rig.serve({}, {}, {})
    t = rig.tracker()
    rig.run(t)
    rig.watching(t)
    line, was = t.lines[0], t.lines[0].feed
    a.config["silent"] = True
    eventually(lambda: line.feed is not was, "the silent line given up")
    a.config["silent"] = False
    eventually(lambda: line.state == "watching" and line.feed not in (None, was), "the line watching again")
    rig.spend(rig.outputs[0])
    rig.world.push_status(rig.script_of(rig.outputs[0]))
    eventually(lambda: rig.events("mempool"), "the mempool event, heard after the silence")


def test_left_alone(tmp):
    """A server that asks to be left alone is left out for hours, its line is held by another server, and nothing more is asked of it."""
    rig = Rig(tmp)
    a, b, c = rig.serve({}, {"notice": NOTICE}, {})
    t = rig.tracker()
    rig.run(t)
    eventually(lambda: t.left(b.name) and t.line_servers[1] == c.name, "left out and traded")
    rig.watching(t)
    assert t.left_out[b.name] - time.time() > 5 * 3600 and [line.server for line in t.lines] == [a.name, c.name]
    time.sleep(0.3)
    assert not b.asked_for("blockchain.scripthash", "blockchain.block")


def test_disagree(tmp):
    """Two servers telling different histories: the output is flagged and nothing is published as spent, until they tell the same."""
    rig = Rig(tmp)
    a, b, c = rig.serve({}, {"history": lambda scripthash, entries: entries[:1]}, {})      # the second has not caught up
    t = rig.tracker()
    rig.run(t)
    rig.watching(t)
    o = rig.outputs[0]
    rig.world.mine([rig.spend(o)])
    eventually(lambda: rig.events("flagged"), "the flag")
    assert "disagree" in rig.events("flagged")[0]["note"] and not rig.events("confirmed") and rig.state(o)[0] == "flagged"
    b.config.pop("history")
    rig.world.push_status(rig.script_of(o))
    eventually(lambda: rig.events("confirmed"), "confirmed once they agree")
    assert rig.state(o)[0] == "spent"


def test_expired(tmp):
    """A spend that leaves the mempool without being mined is recorded as expired, and the output is unspent again."""
    rig = Rig(tmp)
    rig.serve({}, {}, {})
    t = rig.tracker()
    rig.run(t)
    rig.watching(t)
    o = rig.outputs[2]
    spend = rig.spend(o)
    rig.world.push_status(rig.script_of(o))
    eventually(lambda: rig.events("mempool"), "the mempool event")
    rig.world.forget(spend)
    eventually(lambda: rig.events("expired"), "the expired event")
    [event] = rig.events("expired")
    assert event["spend_txid"] == spend and rig.state(o) == ("unspent", None, None, None, 1) and not rig.events("confirmed")


def test_replaced(tmp):
    """A spend in the mempool is replaced by another and no line says so: the re-check finds it, and the first is recorded as expired."""
    rig = Rig(tmp)
    rig.serve({}, {}, {})
    t = rig.tracker()
    rig.run(t)
    rig.watching(t)
    o = rig.outputs[2]
    first = rig.spend(o)
    rig.world.push_status(rig.script_of(o))
    eventually(lambda: rig.events("mempool"), "the mempool event")
    with rig.world.lock:                 # it leaves the mempool and another takes its place, and nothing is pushed
        for h in rig.world.where.pop(first, ()):
            rig.world.history[h] = [e for e in rig.world.history[h] if e["tx_hash"] != first]
    second = rig.world.add(make_tx([o], [(48 * 10 ** 8, rig.keys[7])]))     # pays a larger fee, as a replacement does
    assert second != first
    time.sleep(0.3)
    assert not rig.events("expired")
    t.put("recheck_at", "0")
    eventually(lambda: rig.events("expired") and t.walk is None, "found by the re-check")
    [event] = rig.events("expired")
    assert event["spend_txid"] == first and event["source"] == "recheck"
    assert [e["spend_txid"] for e in rig.events("mempool")] == [first, second]
    assert rig.state(o) == ("mempool", second, None, None, 1)


def test_recheck(tmp):
    """The daily re-check finds a change no line pushed, settles it, and leaves a row saying what it asked."""
    rig = Rig(tmp)
    rig.serve({}, {}, {})
    t = rig.tracker()
    rig.run(t)
    rig.watching(t)
    o = rig.outputs[2]
    rig.world.mine([rig.spend(o)], announce=False)
    t.put("recheck_at", "0")
    eventually(lambda: rig.events("confirmed") and t.walk is None, "found by the re-check")
    [event] = rig.events("confirmed")
    [check] = rig.read("SELECT * FROM rechecks")
    assert event["source"] == "recheck" and check["changed"] == 1 and check["disagreed"] == 0
    assert sorted(json.loads(check["asked"])) == sorted(server.name for server in rig.servers[:2])


def watching(t):
    """Once each line has subscribed the whole watchlist."""
    return eventually(lambda: all(line.state == "watching" and line.done >= len(t.watch) for line in t.lines), "the lines watching")


def test_push_before_a_stop(tmp):
    """A change a line pushed that the tracker did not settle before it stopped is found at the next start, on subscribing again."""
    rig = Rig(tmp)
    a, b, c = rig.serve({}, {}, {})
    first = rig.tracker()
    first.start()                      # the lines, but not the loop: what is pushed is heard, and nothing is made of it
    watching(first)
    first.sweep()
    o = rig.outputs[1]
    height = rig.world.mine([rig.spend(o)], announce=False)
    first.heard([rig.script_of(o)], [rig.world.status(rig.script_of(o))], a.name, pushed=True)
    time.sleep(0.3)
    first.stop()
    said = {r["server"]: r["status"] for r in rig.read("SELECT server, status FROM says WHERE scripthash=?", rig.script_of(o))}
    assert said[a.name] != rig.world.status(rig.script_of(o)), "what was pushed went on record before it was settled"
    second = rig.tracker()
    rig.run(second)
    rig.watching(second)
    eventually(lambda: rig.events("confirmed"), "the confirmed event")
    [event] = rig.events("confirmed")
    assert (event["source"], event["height"]) == ("subscribe", height)
    assert {r["server"]: r["status"] for r in rig.read("SELECT server, status FROM says WHERE scripthash=?", rig.script_of(o))}[a.name] \
        == rig.world.status(rig.script_of(o)), "and is on record now that it is settled"


def test_sweep_before_a_stop(tmp):
    """What the first sweep found to settle, and a stop cut short, is taken up at the next start."""
    rig = Rig(tmp)
    rig.serve({}, {}, {})
    o = rig.outputs[2]
    spend = rig.world.add(make_tx([o], [(49 * 10 ** 8, rig.keys[7])]))     # in the mempool before the tracker ever ran
    first = rig.tracker()
    first.start()
    watching(first)
    first.sweep()                      # it finds the spend; the loop that would settle it never runs
    first.stop()
    assert rig.read("SELECT scripthash FROM found") == [{"scripthash": rig.script_of(o)}] and not rig.events()
    second = rig.tracker()
    rig.run(second)
    rig.watching(second)
    eventually(lambda: rig.events("mempool"), "the mempool event")
    [event] = rig.events("mempool")
    assert (event["spend_txid"], event["source"]) == (spend, "sweep")
    assert rig.read("SELECT scripthash FROM found") == [], "nothing left to settle"


def test_mined_without_a_word(tmp):
    """The output's own spend, seen in the mempool and then mined with no line saying so, is found by the re-check."""
    rig = Rig(tmp)
    rig.serve({}, {}, {})
    t = rig.tracker()
    rig.run(t)
    rig.watching(t)
    o = rig.outputs[0]
    spend = rig.spend(o)
    rig.world.push_status(rig.script_of(o))
    eventually(lambda: rig.events("mempool"), "the mempool event")
    height = rig.world.mine([spend], announce=False)
    time.sleep(0.3)
    assert not rig.events("confirmed")
    t.put("recheck_at", "0")
    eventually(lambda: rig.events("confirmed") and t.walk is None, "found by the re-check")
    [event] = rig.events("confirmed")
    assert (event["source"], event["height"]) == ("recheck", height) and event["note"].endswith("(first seen in the mempool)")


def closes(path):
    """Every tag in the page is closed, in order: a page is served as written, with nothing to mend it."""
    stack = []

    class Check(HTMLParser):
        def handle_starttag(self, tag, attrs):
            if tag not in ("meta", "link", "br", "input", "img"):
                stack.append(tag)

        def handle_endtag(self, tag):
            assert stack and stack[-1] == tag, f"{path.name}: </{tag}> closes {stack[-1:]}"
            stack.pop()

    Check().feed(path.read_text())
    assert not stack, f"{path.name}: left open {stack}"


def test_recheck_stops(tmp):
    """--recheck: the re-check is done, put on record, and the tracker stops of itself."""
    rig = Rig(tmp)
    rig.serve({}, {}, {})
    t = rig.tracker()
    rig.run(t, until_recheck=True)            # it waits for the lines itself, and stops when the re-check is done
    eventually(lambda: rig.read("SELECT * FROM rechecks"), "a re-check on record")
    rig.thread.join(10)
    assert not rig.thread.is_alive(), "still running after its re-check"
    [check] = rig.read("SELECT * FROM rechecks")
    assert json.loads(check["asked"]) == {server.name: 3 for server in rig.servers[:2]} and not rig.events()


def test_site(tmp):
    """The tracker writes the site itself, at start and after an event, in a thread of its own; every page is whole; and an event costs a handful of files."""
    rig = Rig(tmp)
    rig.serve({}, {}, {})
    site = rig.tmp / "site"
    t = rig.tracker(site=site)
    rig.run(t)
    rig.watching(t)
    eventually(lambda: (site / "index.html").exists() and not t.building.is_set(), "the site written at start")
    pages = lambda: sorted(p for p in site.rglob("*.html"))  # noqa: E731

    def state(address):                 # an address's state, as the Outputs page carries it
        page = (site / "outputs.html").read_text()
        data = json.loads(page.split('<script type="application/json" id="data">', 1)[1].split("</script>", 1)[0])
        return {o[0]: o[4] for o in data["outputs"]}[address]

    for path in pages():
        closes(path)
    assert not (site / "o").exists(), "no page per output"
    assert state("known") == "spent" and state("address0") == "unspent"

    def every():
        return {p.name: p.read_bytes() for p in pages()}

    before = every()
    o = rig.outputs[1]
    first = rig.spend(o)
    rig.world.push_status(rig.script_of(o))
    eventually(lambda: rig.state(o)[0] == "mempool" and not t.building.is_set() and every()["index.html"] != before["index.html"],
               "the site written again after the mempool spend")
    after = every()
    assert state("address1") == "unspent", "a spend in the mempool is not written into the site: never spent, as far as the pages say"
    assert first not in (site / "index.html").read_text(), "nor on the home page: the page's own watching finds it"
    home = (site / "index.html").read_text()
    blob = base64.b64decode(home.split('id="watch">', 1)[1].split("</script>", 1)[0].strip())
    flags = {(blob[at + 32:at + 64].hex(), blob[at + 64]): blob[at + 65] for at in range(0, len(blob), 74)}
    assert flags[(o[0], o[1])] == 2, "the page is told to look into it whatever the servers say"
    before = after
    o = rig.outputs[0]
    spend = rig.spend(o)
    rig.world.mine([spend])
    eventually(lambda: not t.building.is_set() and state("address0") == "spent", "the confirmed spend on the Outputs page")
    for path in pages():
        closes(path)
    after = every()
    assert {name for name in after if before.get(name) != after[name]} == {"index.html", "years.html", "flow.html", "about.html", "outputs.html"}
    assert spend in (site / "index.html").read_text(), "the confirmed spend on the home page"
    assert len(after) == 5                              # the five pages of the site, and none per output
    build_site.build(rig.starting, rig.tmp / "tracker.sqlite", site)
    assert every() == after, "nothing changed: nothing written"


def main():
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(threadName)s %(message)s", stream=sys.stderr)
    if "--quiet" in sys.argv:
        for name in ("tracker", "electrum", "electrum_lookup"):
            logging.getLogger(name).setLevel(logging.ERROR)
    tests = [("proof", test_proof)]
    for fault, words in ((broken, "does not name"), (short, "falls short")):
        tests.append((f"header that {words} the one before it" if fault is broken else "header short of its target",
                      lambda tmp, fault=fault, words=words: test_bad_header(tmp, fault, words)))
    tests += [("change", test_change), ("wrong merkle", test_wrong_merkle), ("reorganisation", test_reorg),
              ("missed while down", test_missed_while_down), ("shared out", test_shared_out), ("once", test_once), ("quiet line", test_quiet_line), ("dropped line", test_dropped_line), ("silent line", test_silent_line),
              ("left alone", test_left_alone),
              ("disagreement", test_disagree), ("expired", test_expired), ("replaced in the mempool", test_replaced),
              ("re-check", test_recheck), ("a re-check that stops", test_recheck_stops), ("mined without a word", test_mined_without_a_word),
              ("push before a stop", test_push_before_a_stop), ("sweep before a stop", test_sweep_before_a_stop), ("the site", test_site)]
    for name, test in tests:
        try:
            if test.__code__.co_argcount:
                with tempfile.TemporaryDirectory() as tmp:
                    test(Path(tmp))
            else:
                test()
        finally:
            while RIGS:
                RIGS.pop().close()          # the stand-in servers and the tracker of the test just run
        print(f"ok {name}")


if __name__ == "__main__":
    main()
