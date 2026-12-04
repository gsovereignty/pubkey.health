#!/usr/bin/env python3
"""Write the starting data: every tracked P2PK output once, with what is known of it.

    python3 starting_data.py

Reads the snapshot (data/utxo_set.sqlite), the indexers' answers
(data/indexer.sqlite) and the old scan's record (data/spends.sqlite, read
only), and writes data/starting.sqlite: a row per output with its outpoint,
value, where and when it was made and its status, and for each one the
indexers call spent the height, block time and transaction of its first
spend.

The block time is the scan's where its record reaches, and otherwise the
header's, asked of the servers: the last thing asked about an output
already known spent. From here on nothing of theirs is asked or verified.
The tracker and the site both read this file and nothing older.
"""
import argparse
import json
import logging
import sqlite3
import sys
import time
from collections import Counter
from pathlib import Path

import proof
from electrum_lookup import DEFAULT_SERVERS, Servers, fetch_lines

log = logging.getLogger("starting_data")

SCHEMA = """
CREATE TABLE outputs (
    txid TEXT NOT NULL, vout INTEGER NOT NULL,
    address TEXT NOT NULL, value INTEGER NOT NULL,
    created_height INTEGER NOT NULL, created_time INTEGER NOT NULL,
    status TEXT NOT NULL,                 -- spent | unspent | pending, as the indexers had it
    spend_txid TEXT, spend_height INTEGER, spend_time INTEGER, spend_hash TEXT,
    time_from TEXT NOT NULL,              -- scan | header: where the block time came from
    scripthash TEXT NOT NULL,             -- what an Electrum server knows the script by
    coinbase INTEGER NOT NULL,            -- 1 for a mining reward
    PRIMARY KEY (txid, vout));
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def read_only(path):
    if not path.exists():
        raise SystemExit(f"{path} is missing" + (": run electrum_lookup.py first" if path.name == "indexer.sqlite" else ""))
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def headers(heights, servers, connections):
    """{height: header} for each, asked of the servers; each checked for its own proof of work."""
    got = {}

    def keep(batch, answers, server):
        for (_, params), answer in zip(batch, answers):
            if isinstance(answer, str):
                raw = bytes.fromhex(answer)
                if not proof.meets(raw):
                    raise SystemExit(f"the header of block {params[0]} that {server} gave falls short of its target; nothing kept")
                got[params[0]] = proof.read_header(raw)

    fetch_lines(servers, [("blockchain.block.header", (height,)) for height in heights], keep, connections)
    return got


def main():
    here = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--server", action="append", metavar="HOST:PORT",
                        help="a server to ask for the block headers; may be given more than once (default: several public ones)")
    parser.add_argument("--out", type=Path, default=here / "data" / "starting.sqlite")
    parser.add_argument("--snapshot", type=Path, default=here / "data" / "utxo_set.sqlite")
    parser.add_argument("--indexer", type=Path, default=here / "data" / "indexer.sqlite")
    parser.add_argument("--scan-db", type=Path, default=here / "data" / "spends.sqlite")
    parser.add_argument("--connections", type=int, default=0, help="lines open at once (default: one per server)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    started = time.time()

    snapshot, indexer, scan = read_only(args.snapshot), read_only(args.indexer), read_only(args.scan_db)
    outputs = snapshot.execute("SELECT txid, vout, address, value, height, block_time, is_coinbase FROM utxos WHERE script_type='p2pk'").fetchall()
    answers = {(t, v): (status, height, spend_txid, checked_at) for t, v, status, height, spend_txid, checked_at in
               indexer.execute("SELECT txid, vout, status, height, spend_txid, checked_at FROM answers")}
    hashes = {(t, v): h for t, v, h in indexer.execute("SELECT txid, vout, scripthash FROM scripts")}
    recorded = {(t, v): (height, block_hash, block_time, spend_txid) for t, v, height, block_hash, block_time, spend_txid in
                scan.execute("SELECT txid, vout, height, block_hash, block_time, spend_txid FROM spends")}
    kept = dict(indexer.execute("SELECT key, value FROM meta"))
    as_of = int(kept["tip_height"])
    log.info("%d P2PK outputs; the indexers answered for %d as of block %d; the scan's record holds %d spends",
             len(outputs), len(answers), as_of, len(recorded))
    if any((t, v) not in answers or (t, v) not in hashes for t, v, *_ in outputs):
        raise SystemExit("the indexers have not answered for every output; run electrum_lookup.py first")

    rows, need, from_scan = [], set(), 0
    for txid, vout, address, value, created, created_time, coinbase in outputs:
        status, height, spend_txid, _ = answers[(txid, vout)]
        if status == "unclear":
            raise SystemExit(f"{txid}:{vout} is unclear to the indexers; settle it before starting from it")
        block_hash = block_time = source = None
        if status != "spent":
            source = "none"
        if status == "spent":
            record = recorded.get((txid, vout))
            if record and record[0] == height and record[3] == spend_txid:     # the scan saw it in the block itself
                block_hash, block_time, source = record[1], record[2], "scan"
                from_scan += 1
            elif record:
                raise SystemExit(f"{txid}:{vout}: the scan's record and the indexers disagree ({record[0]}/{record[3][:8]} against {height}/{spend_txid[:8]})")
            else:
                need.add(height)
        rows.append([txid, vout, address, value, created, created_time, status, spend_txid, height, block_time, block_hash,
                     source, hashes[(txid, vout)], coinbase])

    if need:
        log.info("the scan has not reached %d of the known spent: asking for the headers of %d blocks", sum(r[8] in need for r in rows if r[6] == "spent"), len(need))
        pins = sqlite3.connect(":memory:")          # the certificates taken on first use by the lookup, so the same servers are known again
        pins.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        pins.executemany("INSERT INTO meta VALUES (?,?)", [(k, v) for k, v in kept.items() if k in ("certificates", "certificate")])
        servers = Servers(args.server or list(DEFAULT_SERVERS), pins, 1.0)
        servers.check()
        if not servers.live():
            raise SystemExit("none of the servers can be asked; name others with --server host:port")
        got = headers(sorted(need), servers, args.connections or len(servers.live()))
        missing = need - got.keys()
        if missing:
            raise SystemExit(f"no server gave the header of {len(missing)} blocks (the first is {min(missing)}); run this again")
        for row in rows:
            if row[6] == "spent" and row[8] in got:
                row[9], row[10], row[11] = got[row[8]].time, got[row[8]].hash, "header"
        log.info("%d headers asked; their times run from %s to %s", len(got),
                 time.strftime("%Y-%m-%d", time.gmtime(min(h.time for h in got.values()))),
                 time.strftime("%Y-%m-%d", time.gmtime(max(h.time for h in got.values()))))

    # a file is replaced whole or not at all
    args.out.parent.mkdir(parents=True, exist_ok=True)
    part = args.out.with_name(args.out.name + ".part")
    for stale in (part, Path(str(part) + "-wal"), Path(str(part) + "-shm")):
        stale.unlink(missing_ok=True)
    try:
        write(part, rows, as_of, int(kept.get("ran_at", time.time())), kept)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    bad = sqlite3.connect(f"file:{part}?mode=ro", uri=True).execute(
        "SELECT count(*) FROM outputs WHERE status='spent' AND (spend_height IS NULL OR spend_time IS NULL OR spend_txid IS NULL)").fetchone()[0]
    if bad:
        part.unlink()
        raise SystemExit(f"{bad} known spent without a height, a block time and a transaction; nothing written")
    part.replace(args.out)

    by = Counter(row[6] for row in rows)
    print(f"{kept.get('server', 'the servers')}, as of block {as_of:,}:")
    for status in ("spent", "unspent", "pending"):
        print(f"  {status:8} {by[status]:>7,}   {sum(r[3] for r in rows if r[6] == status) / 1e8:>14,.2f} BTC")
    print(f"  {from_scan:,} block times from the scan's record, {sum(r[11] == 'header' for r in rows):,} from headers asked of the servers; "
          f"{time.time() - started:.0f} s in all; kept in {args.out}")


def write(part, rows, as_of, asked_at, kept):
    db = sqlite3.connect(part)
    db.executescript(SCHEMA)
    db.executemany("INSERT INTO outputs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    db.executemany("INSERT INTO meta VALUES (?,?)", [
        ("as_of_block", str(as_of)),
        ("as_of_at", str(asked_at)),         # when the indexers were asked: ages on the site are reckoned to this
        ("as_of_time", time.strftime("%Y-%m-%d %H:%M", time.gmtime(asked_at)) + " UTC"),
        ("built_at", str(int(time.time()))), ("servers", kept.get("server", "")),
        ("time_from", json.dumps(dict(Counter(row[11] for row in rows)))),
        ("counts", json.dumps({status: [n, sum(r[3] for r in rows if r[6] == status) / 1e8] for status, n in Counter(r[6] for r in rows).items()}))])
    db.commit()
    db.close()


if __name__ == "__main__":
    main()
