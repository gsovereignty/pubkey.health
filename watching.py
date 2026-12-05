"""The tracker's watchlist: what the lines say of it, and what is made of that.

A mixin: `self` is a Tracker (tracker.py), which brings the record and
the chain on record (record.py).
"""
import json
import logging
import time
from collections import Counter

import proof
from electrum import ElectrumError
from electrum_lookup import Servers, fetch_lines
from proof import ProofError
from record import BATCH, RATE_LIMIT, settled

log = logging.getLogger("tracker")


class Watching:
    # what the lines say

    def heard(self, batch, answers, server, pushed):
        """Keep what a server says of scripts — the status its subscription returns — and note any that is not what it said before.

        What a line pushes goes on record only once what it says is settled
        (acknowledged): should the tracker stop in between, the next start
        finds the status changed on subscribing again, and nothing is lost.
        """
        changed = []
        with self.lock:
            now = int(time.time())
            for scripthash, status in zip(batch, answers):
                if not isinstance(status, str):
                    continue                # refused, or nothing said: the daily re-check still asks
                was = self.said.get((scripthash, server))
                if was is None and not pushed:
                    was = self.ref.get(scripthash)      # a server new to the script: what any server last said of it, since all reckon it alike
                if was is not None and status != was:
                    changed.append(scripthash)
                if pushed:
                    self.pushed[(scripthash, server)] = status
                else:
                    self.said[(scripthash, server)] = self.ref[scripthash] = status
                    self.db.execute("INSERT OR REPLACE INTO says VALUES (?,?,?,?)", (scripthash, server, status, now))
            self.db.commit()
        for scripthash in changed:
            self.inbox.put(("change", scripthash, "push" if pushed else "subscribe",
                            f"{server} " + ("pushed a change" if pushed else "found it changed on subscribing again")))

    def acknowledged(self, scripthash):
        """What the lines pushed about a script is settled: it is now what the record rests on, and goes on record as said."""
        with self.lock:
            for key in [key for key in self.pushed if key[0] == scripthash]:
                status = self.pushed.pop(key)
                self.said[key] = self.ref[scripthash] = status
                self.db.execute("INSERT OR REPLACE INTO says VALUES (?,?,?,?)", (*key, status, int(time.time())))
            self.db.execute("DELETE FROM found WHERE scripthash=?", (scripthash,))   # nor has a sweep's finding anything left to settle
            self.db.commit()

    def compared(self):
        """Once every script is subscribed on its lines, what the lines a script is on say of it is compared.

        The first time, a difference on more than one script in a hundred
        means the servers do not reckon status alike, and from then on each is
        compared with itself from before only.
        """
        if self.compared_done or not self.covered():
            return
        with self.lock:
            self.compared_done = True
            differ = []
            for h in self.watch:
                servers = [line.server for line in self.cover.get(h, ()) if h in line.mine]
                if len({self.said.get((h, s)) for s in servers} - {None}) > 1:
                    differ.append((h, servers))
        if not self.compared_before:
            self.compared_before = True
            if len(differ) > len(self.watch) // 100:
                log.warning("the lines tell different status for %d of %d scripts: they do not reckon status alike, "
                            "so from now on each is compared with itself from before only", len(differ), len(self.watch))
                return
        for h, servers in differ:
            self.inbox.put(("change", h, "subscribe", f"{' and '.join(servers)} tell different status"))

    def notice(self, server, reply):
        """What a line pushed: a refusal naming no request, a script's new status, or a new block header."""
        if "method" not in reply:
            message = str((reply.get("error") or {}).get("message", reply))[:160]
            if RATE_LIMIT.search(message):
                self.leave_out(server, f"it asks to be left alone: {message}")
            else:
                log.warning("%s says, naming no request: %s", server, message)
            return
        method, params = reply["method"], reply["params"]
        if method == "blockchain.scripthash.subscribe":
            self.heard([params[0]], [params[1]], server, True)
        elif method == "blockchain.headers.subscribe":
            try:
                self.follow(params[0]["height"], bytes.fromhex(params[0]["hex"]), server)
            except (ProofError, ConnectionError, OSError, ValueError, KeyError) as e:
                log.error("a header for block %s from %s is not taken on record: %s", params[0].get("height") if isinstance(params[0], dict) else "?", server, e)

    # what is made of it

    def changed(self, scripthash, source, detail, tries=0):
        """A watched script is said to have changed: ask its history, compare the lines, and settle its outputs on what they agree.

        `source` is what said so (push, subscribe, sweep, recheck, reorg),
        `detail` who and how.
        """
        why = f"{source}: {detail}"
        outpoints = self.watch.get(scripthash)
        if not outpoints:
            return self.acknowledged(scripthash)       # no longer watched: everything on it is spent and proved
        covering = self.covering(scripthash)                 # the lines it is on, and if fewer than two, others open to make two
        asked = (covering + [line.server for line in self.up() if line.server not in covering])[:2] \
            or [n for n in self.candidates if not self.left(n)][:2]
        said, refused = {}, {}
        for server in asked:
            try:
                answer = self.ask([("blockchain.scripthash.get_history", (scripthash,))], server)[0][0]
            except ConnectionError as e:
                refused[server] = str(e)[:100]
                continue
            if isinstance(answer, list) and all(isinstance(e, dict) and "tx_hash" in e and "height" in e for e in answer):
                said[server] = answer
            else:
                refused[server] = answer.message[:100] if isinstance(answer, ElectrumError) else "no answer"
        if not said:
            log.warning("%s: no server would tell the history of %s (%s); asked again in a minute", why, scripthash[:12], refused)
            return self.park(scripthash, source, detail, tries, 60)
        if len({tuple(settled(entries)) for entries in said.values()}) > 1:
            return self.dispute(scripthash, source, detail, tries, said)
        if self.parked.pop(scripthash, None):
            log.info("%s: the servers tell the same of %s now", why, scripthash[:12])
        servers = ", ".join(said)
        for outpoint in outpoints:
            try:
                self.settle(outpoint, scripthash, next(iter(said.values())), source, servers)
            except (ProofError, ValueError) as e:
                self.flag(outpoint, source, servers, f"what the servers say does not hold: {e}")
            except (ConnectionError, OSError) as e:
                log.warning("%s: %s:%s could not be settled now (%s); asked about again in a minute", why, outpoint[0][:12], outpoint[1], e)
                return self.park(scripthash, source, detail, tries, 60)       # what was pushed stays off the record until this is done
        self.acknowledged(scripthash)

    def park(self, scripthash, source, detail, tries, seconds):
        """Ask about a script again in `seconds`."""
        self.parked[scripthash] = (time.time() + seconds, tries, source, detail)

    def dispute(self, scripthash, source, detail, tries, said):
        """Two servers tell different histories: wait and ask again; still so at the end of `disputed`, and the outputs are flagged."""
        if tries < len(self.disputed):
            log.info("%s: the servers disagree on %s; asked again in %d s", f"{source}: {detail}", scripthash[:12], self.disputed[tries])
            return self.park(scripthash, source, detail, tries + 1, self.disputed[tries])
        told = "; ".join(f"{server}: {len(entries)} entries, the last {entries[-1]['tx_hash'][:12]} in block {entries[-1]['height']}"
                         if entries else f"{server}: nothing" for server, entries in said.items())
        for outpoint in self.watch.get(scripthash, []):
            self.flag(outpoint, source, ", ".join(said), f"the servers disagree ({told})")
        self.acknowledged(scripthash)

    def settle(self, outpoint, scripthash, entries, source, servers):
        """Put an output on what the servers agree its script did: spent in a block (and proved so), in the mempool, or neither."""
        txid, vout = outpoint
        row = self.output(outpoint)
        funding = {t for t, _ in self.watch[scripthash]}
        others = sorted({(e["height"], e["tx_hash"]) for e in entries if e["tx_hash"] not in funding})      # the script's other transactions
        spends = {}                                     # whether each has this output among its inputs
        for height, tx in others:
            if (*outpoint, tx) in self.cleared:
                spends[tx] = False                      # read before, and it does not: a transaction does not change
            else:
                spends[tx] = proof.spends(self.transaction(tx), outpoint)[1]
                if not spends[tx]:
                    self.keep("INSERT OR IGNORE INTO cleared VALUES (?,?,?)", (*outpoint, tx))
        first = next(((height, tx) for height, tx in others if height > 0 and spends[tx]), None)
        if first:
            return self.confirm(outpoint, row, scripthash, first, source, servers)
        if row["status"] == "spent" and row["by"] == "tracker":
            still = self.chain.on_record(row["spend_height"]) and self.chain.header(row["spend_height"]).hash == row["spend_hash"]
            if still:
                return self.flag(outpoint, source, servers, f"block {row['spend_height']} is on the chain on record with the spend in it, "
                                          "but the servers no longer list the spend")
            self.event("reverted", outpoint, row["spend_txid"], row["spend_height"], row["spend_hash"], row["spend_time"], source, servers,
                       note="the servers no longer list the spend, and its block is not on the chain on record")
            self.watch_again(outpoint, scripthash)
            row = self.output(outpoint)
        pending = sorted({tx for height, tx in others if height <= 0 and spends[tx]})
        for tx in pending:
            if tx not in (row["mempool_txid"], row["spend_txid"]):
                self.event("mempool", outpoint, tx, source=source, servers=servers, note="a spend seen in the mempool")
        if row["mempool_txid"] and row["mempool_txid"] not in pending:
            self.event("expired", outpoint, row["mempool_txid"], source=source, servers=servers, note="it left the mempool without being mined")
        was, status = row["status"], "mempool" if pending else "unspent"
        self.keep("UPDATE outputs SET status=?, mempool_txid=?, spend_txid=NULL, spend_height=NULL, spend_time=NULL, spend_hash=NULL, "
                  "updated_at=? WHERE txid=? AND vout=?", (status, pending[0] if pending else None, int(time.time()), txid, vout))
        if was == "flagged":
            self.event("settled", outpoint, source=source, servers=servers, note=f"the servers agree again: {status}")

    def confirm(self, outpoint, row, scripthash, first, source, servers):
        """A spend in a block: the four checks, and only then on record as spent and off the watchlist."""
        txid, vout = outpoint
        height, spend_txid = first
        if row["status"] == "spent" and (row["spend_txid"], row["spend_height"]) == (spend_txid, height):
            return                                     # on record already, and proved when it was taken on
        if height > self.chain.height():
            self.follow(height)
            if height > self.chain.height():
                raise ConnectionError(f"block {height} is not on the chain on record yet (it stands at block {self.chain.height()})")
        branch = self.ask([("blockchain.transaction.get_merkle", (spend_txid, height))], servers.split(", ")[0])[0][0]
        if not isinstance(branch, dict):
            raise ConnectionError(f"no server would give the merkle branch of {spend_txid[:12]}: {getattr(branch, 'message', branch)}")
        kept = proof.prove(self.transaction(spend_txid), outpoint, branch, self.chain)
        if row["status"] == "spent" and row["by"] == "tracker":
            self.event("reverted", outpoint, row["spend_txid"], row["spend_height"], row["spend_hash"], row["spend_time"], "reorg", servers,
                       note=f"the spend is in block {height} on the chain on record, not in block {row['spend_height']}")
        self.event("confirmed", outpoint, spend_txid, height, kept["block_hash"], kept["block_time"], source, servers, kept,
                   "the transaction has the output among its inputs, the merkle branch places it in the block, and the header is on the "
                   "chain on record" + (" (first seen in the mempool)" if row["mempool_txid"] == spend_txid else ""))
        self.keep("UPDATE outputs SET status='spent', spend_txid=?, spend_height=?, spend_time=?, spend_hash=?, mempool_txid=NULL, "
                  "time_from='event', by='tracker', watched=0, updated_at=? WHERE txid=? AND vout=?",
                  (spend_txid, height, kept["block_time"], kept["block_hash"], int(time.time()), txid, vout))
        self.watch[scripthash] = [o for o in self.watch.get(scripthash, []) if o != outpoint]
        if not self.watch.get(scripthash):
            self.watch.pop(scripthash, None)

    def flag(self, outpoint, source, servers, note):
        """Flag an output: the servers disagree, or what they say does not hold. Nothing is published as settled until it clears."""
        if self.output(outpoint)["status"] != "flagged":
            self.event("flagged", outpoint, source=source, servers=servers, note=note)
            self.keep("UPDATE outputs SET status='flagged', updated_at=? WHERE txid=? AND vout=?", (int(time.time()), *outpoint))

    def flagged_again(self):
        """The chain on record moved: every output still flagged is asked about again."""
        with self.lock:
            flagged = [row[0] for row in self.db.execute("SELECT scripthash FROM outputs WHERE status='flagged' AND watched=1")]
        for scripthash in flagged:
            self.inbox.put(("change", scripthash, "reorg", "the chain on record moved"))

    def watch_again(self, outpoint, scripthash):
        """Back on the watchlist after its spend left the chain; the lines are told to watch its script again."""
        self.keep("UPDATE outputs SET status='unspent', spend_txid=NULL, spend_height=NULL, spend_time=NULL, spend_hash=NULL, "
                  "mempool_txid=NULL, watched=1, updated_at=? WHERE txid=? AND vout=?", (int(time.time()), *outpoint))
        with self.lock:
            if outpoint not in self.watch.setdefault(scripthash, []):
                self.watch[scripthash].append(outpoint)
            if scripthash not in self.cover:             # shared out to the lines again, like any script on no line
                self.order.append(scripthash)
                self.cover[scripthash] = set()
            for line in list(self.cover[scripthash]):
                self.cover[scripthash].discard(line)
                line.mine.discard(scripthash)
                line.pending.discard(scripthash)
            self.first = self.second = 0
        self.inbox.put(("change", scripthash, "reorg", "after its spend left the chain"))

    def transaction(self, txid):
        """A transaction's raw bytes, asked for once and kept."""
        with self.lock:
            row = self.db.execute("SELECT raw FROM txs WHERE txid=?", (txid,)).fetchone()
        if row:
            return row[0]
        raw = self.ask([("blockchain.transaction.get", (txid,))])[0][0]
        if not isinstance(raw, str):
            raise ConnectionError(f"no server would give transaction {txid[:12]}: {getattr(raw, 'message', raw)}")
        bytes.fromhex(raw)
        self.keep("INSERT OR IGNORE INTO txs VALUES (?,?)", (txid, raw))
        time.sleep(self.pause)                  # one at a time, a second apart: a long history is not a burst
        return raw

    # asking everything, once and then once a day

    def unlisted(self, scripthash, entries):
        """Does a history hold anything but the transactions that made the watched outputs on a script?"""
        funding = {t for t, _ in self.watch.get(scripthash, [])}
        return any(e["tx_hash"] not in funding for e in entries)

    def stale(self, scripthash, entries):
        """Is there something in a history that the record does not have?

        Only a transaction that is neither one of those that made the
        watched outputs, nor the output's own spend in the mempool, nor
        one already read and found not to spend the output: a script
        used many times has other transactions in its history for good,
        and they are not a change.
        """
        funding = {t for t, _ in self.watch[scripthash]}
        confirmed = {(e["tx_hash"], e["height"]) for e in entries if e["height"] > 0}
        for outpoint in self.watch[scripthash]:
            row = self.output(outpoint)
            if row["status"] == "spent":
                if (row["spend_txid"], row["spend_height"]) not in confirmed:
                    return True
            elif any(not (e["height"] <= 0 and e["tx_hash"] == row["mempool_txid"]) and (*outpoint, e["tx_hash"]) not in self.cleared
                     for e in entries if e["tx_hash"] not in funding):
                return True             # the output's own spend in the mempool, once in a block, is a change too
        return False

    def sweep(self):
        """The first time: the history of every watched script once, to catch any spend since the answers were taken."""
        scripts = sorted(self.watch)
        busy = {line.server for line in self.lines}
        names = [n for n in self.candidates if not self.left(n) and n not in busy] or [n for n in self.candidates if not self.left(n)]
        found, unanswered = [0], [0]
        log.info("the first time: the history of %d watched scripts, asked once of %s", len(scripts), ", ".join(names))

        def keep(batch, answers, server):
            for (_, params), answer in zip(batch, answers):
                if not isinstance(answer, list):
                    unanswered[0] += 1
                elif self.unlisted(params[0], answer):
                    found[0] += 1
                    with self.lock:         # on record until settled: a stop before then does not lose it
                        self.db.execute("INSERT OR IGNORE INTO found VALUES (?,?,?,?)", (params[0], int(time.time()), server, "the first sweep found a spend"))
                        self.db.commit()
                    self.inbox.put(("change", params[0], "sweep", f"{server} the first sweep found a spend"))

        with self.lock:
            servers = Servers(names, self.db, self.pause)
            servers.tls = self.tls
        try:
            fetch_lines(servers, [("blockchain.scripthash.get_history", (h,)) for h in scripts], keep, len(names))
        except SystemExit as e:
            log.error("the first sweep stopped early (%s); it is taken up again at the next start", e)
            return
        for name, pin in servers.pins.items():
            self.pinned(name, pin)
        self.put("swept_at", str(int(time.time())))
        self.put("recheck_at", str(int(time.time()) + self.recheck_every))      # the first re-check is a day after the sweep, not on its heels
        log.info("the first sweep is done: %d histories asked, %d unanswered, %d with something to settle", len(scripts), unanswered[0], found[0])

    def recheck(self, now):
        """The daily re-check, a batch at a time between everything else: every watched script's history again, from the lines
        it is on, and what they say compared with each other and with the record."""
        if self.walk is None:
            if now < float(self.get("recheck_at", "0") or 0):
                return
            self.walk = {"started": now, "scripts": sorted(self.watch), "at": 0, "next": 0.0, "asked": Counter(), "changed": 0, "disagreed": 0}
            log.info("the re-check begins: %d watched scripts, asked of %s", len(self.walk["scripts"]),
                     ", ".join(line.server for line in self.up()) or "no line open yet")
        walk = self.walk
        if walk["at"] >= len(walk["scripts"]):
            return self.finish_recheck(walk)
        ready = [line for line in self.up() if line.state == "watching"]
        if now < walk["next"] or not ready or not self.covered():
            return                  # once every script is on its lines: a line still subscribing has a batch a second of its own
        batch = [h for h in walk["scripts"][walk["at"]:walk["at"] + BATCH] if h in self.watch]
        walk["at"], walk["next"] = walk["at"] + BATCH, now + self.pause
        said = {}
        for line in ready:
            with self.lock:
                mine = [h for h in batch if h in line.mine]
            if not mine:
                continue
            try:
                said[line.server] = dict(zip(mine, line.feed.call([("blockchain.scripthash.get_history", (h,)) for h in mine])))
            except (ConnectionError, OSError) as e:
                log.warning("the re-check: %s", e)
                continue
            walk["asked"][line.server] += len(mine)
        for h in batch:
            answers = [a[h] for a in said.values() if isinstance(a.get(h), list)]
            if not answers:
                continue
            if len({tuple(settled(a)) for a in answers}) > 1:
                walk["disagreed"] += 1
                self.inbox.put(("change", h, "recheck", "the lines disagree"))
            elif self.stale(h, answers[0]):
                walk["changed"] += 1
                self.inbox.put(("change", h, "recheck", "found a change"))

    def finish_recheck(self, walk):
        self.put("recheck_at", str(int(walk["started"] + self.recheck_every)))
        self.keep("INSERT OR REPLACE INTO rechecks VALUES (?,?,?,?,?,?)",
                  (int(walk["started"]), int(time.time()), json.dumps(dict(walk["asked"])), walk["changed"], walk["disagreed"],
                   "histories asked of each line open; a change is settled, a disagreement flags the output"))
        log.info("the re-check is done in %d s: %s asked; %d with a change to settle, %d the lines disagree on",
                 time.time() - walk["started"], ", ".join(f"{n} of {s}" for s, n in walk["asked"].items()) or "nothing",
                 walk["changed"], walk["disagreed"])
        self.walk, self.rechecked = None, True
