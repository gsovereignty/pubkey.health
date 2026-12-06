#!/usr/bin/env python3
"""Write the site: static files, rebuilt as spends happen.

    python3 build_site.py                   # once, from the record, into site/
    python3 build_site.py --no-tracker      # from the starting data alone, before the tracker has run

The home page is the mockup's "Year panels" design (summary figures, first
spends by year with an outputs/BTC switch, how long they slept, the latest
first spends, the largest never spent), the
second view its "Creation to spend", and every address has a page. Every
figure is worked out here and written into the pages: nothing is fetched
when they are opened, and nothing needs a backend. The tracker calls
build() after each event; only the files whose content changed are written
again.

An output stands as the starting data has it, with what the tracker has
found since on top of it (its database is read only, and need not exist).
The home page also watches on its own, in the browser: see watchlist.
"""
import argparse
import base64
import hashlib
import json
import logging
import sqlite3
import shutil
import sys
import time
from collections import defaultdict
from pathlib import Path

import nostr
import site_pages
from site_pages import EXPLORER, MONTHS, YEAR, day

log = logging.getLogger("build_site")

MADE = 2009                 # the outputs were made in 2009 and 2010
FIRST = 2011                # the first year any of them was spent
NEVER = 16                  # the row of the never spent in the creation-to-spend grid: above 2011 to 2026
SLOTS = 18                  # columns in "How long they slept": from 0 to 17 years, and more as the oldest grow


def status(entries):
    """The status a server gives a script: the SHA-256 of "transaction:height:" for each entry of its history, as ElectrumX forms it."""
    return hashlib.sha256("".join(f"{e['tx_hash']}:{e['height']}:" for e in entries).encode()).hexdigest()


def load(starting, tracker, indexer=None):
    """(every output as it stands, what is said of the whole, what the tracker adds).

    `indexer` is the indexers' answers the starting data was built from:
    where the tracker has not yet heard a watched script, the status its
    history had there stands the page in good stead.
    """
    db = sqlite3.connect(f"file:{starting}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        rows = {(r["txid"], r["vout"]): dict(r) for r in db.execute("SELECT * FROM outputs")}
        meta = dict(db.execute("SELECT key, value FROM meta"))
    finally:
        db.close()
    for row in rows.values():
        if row["status"] == "pending":
            row["status"] = "mempool"
    live = {"events": 0, "confirmed": 0, "chain_tip": 0, "latest": 0, "said": {}, "as_of_at": int(meta.get("as_of_at") or 0)}
    if tracker and Path(tracker).exists():
        db = sqlite3.connect(f"file:{tracker}?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")                 # one look at the record: the tracker may be writing to it meanwhile
        try:
            notes = {(txid, vout): note for txid, vout, note in db.execute("SELECT txid, vout, note FROM events WHERE kind='flagged' ORDER BY id")}
            for r in db.execute("SELECT * FROM outputs"):       # what the tracker has found since lies on top: of a watched output its word is the later one
                row = rows.get((r["txid"], r["vout"]))
                if row is None:
                    continue
                row.update(status=r["status"], spend_txid=r["spend_txid"] or r["mempool_txid"], spend_height=r["spend_height"],
                           spend_time=r["spend_time"], time_from="event" if r["by"] == "tracker" and r["status"] == "spent" else row["time_from"],
                           note=notes.get((r["txid"], r["vout"])))
            live = {"events": db.execute("SELECT count(*) FROM events WHERE kind NOT IN ('flagged', 'settled')").fetchone()[0],
                    "confirmed": db.execute("SELECT count(*) FROM outputs WHERE by='tracker' AND status='spent'").fetchone()[0],
                    "chain_tip": db.execute("SELECT max(height) FROM headers").fetchone()[0] or 0,
                    "latest": db.execute("SELECT max(at) FROM events").fetchone()[0] or 0,
                    "said": dict(db.execute("SELECT scripthash, status FROM says WHERE status IS NOT NULL ORDER BY at")),   # the latest said of each wins
                    "as_of_at": int(meta.get("as_of_at") or 0)}
        finally:
            db.close()
    if indexer and Path(indexer).exists():
        db = sqlite3.connect(f"file:{indexer}?mode=ro", uri=True)
        try:
            watched = {row["scripthash"] for row in rows.values() if row["status"] != "spent"}
            for scripthash, entries in db.execute("SELECT scripthash, entries FROM history"):
                if scripthash in watched:
                    live["said"].setdefault(scripthash, status(json.loads(entries)))    # the tracker's word is the later one
        finally:
            db.close()
    for row in rows.values():               # a spend in the mempool is not written into the site: the page asks the servers for it itself
        if row["status"] == "mempool":
            row.update(status="unspent", spend_txid=None, spend_height=None, spend_time=None, moving=True)
    return list(rows.values()), meta, live


def cells(rows):
    """One group for each month of creation and year of first spend (the never spent in a row of their own): count, BTC, the largest three."""
    groups = defaultdict(list)
    for r in rows:
        if r["status"] == "flagged":
            continue                                # in none until it is settled
        made = time.gmtime(r["created_time"])
        spent = r["status"] == "spent"
        groups[((made.tm_year - MADE) * 12 + made.tm_mon - 1, time.gmtime(r["spend_time"]).tm_year - FIRST if spent else NEVER)].append(r)
    out = []
    for (cx, cy), group in sorted(groups.items()):
        top = sorted(group, key=lambda r: (-r["value"], r["txid"]))[:3]
        out.append({"cx": cx, "cy": cy, "n": len(group), "btc": btc(group),
                    "top": [[r["value"] / 1e8, r["created_time"], r["spend_time"] if r["status"] == "spent" else None, r["txid"], r["vout"],
                             r["spend_txid"] or "", r["address"]] for r in top]})
    return out


def btc(group):
    return round(sum(r["value"] for r in group) / 1e8, 2)


def figures(rows, meta, live):
    """Everything the pages show, as the mockup's data had it, and what has changed since."""
    spent = [r for r in rows if r["status"] == "spent"]
    never = [r for r in rows if r["status"] == "unspent"]
    flagged = [r for r in rows if r["status"] == "flagged"]
    # ages are reckoned to this instant: the day the site is written (so they do not shift between one rebuild and the next),
    # or later still where the indexers were asked, or an event recorded, after the day began
    as_of = max(int(time.time()) // 86400 * 86400, int(meta.get("as_of_at") or 0), live["latest"])
    block = int(meta.get("as_of_block") or 0)
    when = lambda r: time.gmtime(r["spend_time"])  # noqa: E731
    last = max(when(r).tm_year for r in spent)
    years = []
    for year in range(FIRST, last + 1):
        of = [r for r in spent if when(r).tm_year == year]
        months = [[r for r in of if when(r).tm_mon == m] for m in range(1, 13)]
        years.append({"y": year, "n": len(of), "btc": btc(of), "m": [len(month) for month in months], "mb": [btc(month) for month in months]})
    slept, ages = defaultdict(list), defaultdict(list)
    for r in spent:
        slept[int((r["spend_time"] - r["created_time"]) // YEAR)].append(r)
    for r in never:
        ages[int((as_of - r["created_time"]) // YEAR)].append(r)
    buckets = lambda groups: [{"yr": y, "n": len(g), "btc": btc(g)} for y, g in sorted(groups.items())]  # noqa: E731
    today = time.strftime("%Y-%m-%d", time.gmtime(as_of))
    todays = [r for r in spent if time.strftime("%Y-%m-%d", when(r)) == today]
    newest = lambda group, n: [  # noqa: E731  the feed's rows: made, spent, BTC, outpoint, spending transaction, address
        [r["created_time"], r["spend_time"], r["value"] / 1e8, r["txid"], r["vout"], r["spend_txid"], r["address"]]
        for r in sorted(group, key=lambda r: (r["spend_time"], r["txid"]), reverse=True)[:n]]
    at_start = {status: n for status, (n, _) in json.loads(meta.get("counts", "{}")).items()}
    events, confirmed, tip = live["events"], live["confirmed"], live["chain_tip"]
    verified = f"block headers this site's own code has verified from the genesis block to block {tip:,}" if tip else ""
    if confirmed and tip:                      # what has been found since the starting point, and what it rests on
        since = (f"Since then the tracker has recorded {confirmed:,} first spend{'' if confirmed == 1 else 's'}, each checked against {verified}. ")
    elif tip:
        since = f"Since then the tracker has checked {verified}, and is watching for the next spend. "
    else:
        since = ""
    footer = (f"First spends as public Electrum indexers told of them, as of block {block:,}. " + since
              + "\u201cNever spent\u201d is the indexers\u2019 word: without a full node there is no proof of it.")
    made = time.gmtime(as_of)
    still = {"chip": f"As of block {block:,} · {day(int(meta.get('as_of_at') or 0))}",       # what an output's page says: the same from one event to the next,
             "footer": (f"First spends as public Electrum indexers told of them, as of block {block:,}. "    # so that only a page whose output changed is written again
                        + ("Since then the tracker has watched for each new spend and proved it itself against block headers checked from the "
                           "genesis block up; what it has found is on the timeline. " if tip
                           else "The tracker is not running: nothing has been watched since. ")
                        + "\u201cNever spent\u201d is the indexers\u2019 word: without a full node there is no proof of it.")}
    return {
        "asof": {"block": block, "at": as_of},
        "chip": f"As of block {block:,} · {day(as_of)}" + (f" · {events:,} event{'' if events == 1 else 's'} since" if events else ""),
        "totals": {"outputs": len(rows), "btc": btc(rows), "spent": len(spent), "spent_btc": btc(spent), "unspent": len(never),
                   "unspent_btc": btc(never), "flagged": len(flagged),
                   "rewards": sum(r["coinbase"] for r in rows),
                   "created2009": sum(time.gmtime(r["created_time"]).tm_year == MADE for r in rows),
                   "spent_at_start": at_start.get("spent", 0), "never_at_start": at_start.get("unspent", 0),
                   "pending_at_start": at_start.get("pending", 0)},
        "today": {"n": len(todays), "btc": btc(todays), "label": f"{made.tm_mday} {MONTHS[made.tm_mon - 1]}"},
        "years": years, "lastYear": last, "sleep": buckets(slept), "ages": buckets(ages),
        "slots": max(SLOTS, max(ages, default=0) + 1),
        "latest": newest(spent, 12),
        "never": [[r["value"] / 1e8, r["created_time"], r["created_height"], r["txid"], r["vout"], r["address"]]
                  for r in sorted(never, key=lambda r: (-r["value"], r["txid"]))[:8]],
        "cells": cells(rows), "months": 24, "neverRow": NEVER, "firstYear": FIRST, "firstMade": MADE,
        "tracker": {"events": events, "confirmed": confirmed, "chain_tip": tip},
        "explorer": EXPLORER, "footer": footer, "still": still}


WATCH = 74                # bytes per output in what the home page watches itself: script hash 32, transaction 32, output 1, a flag 1, status 8
SERVERS = ["wss://blackie.c3-soft.com:57004", "wss://btc.electroncash.dk:60004", "wss://fulcrum.grey.pw:51004",
           "wss://electrum.jhoenicke.de:50010", "wss://bitcoinserver.nl:50004", "wss://electrum.petrkr.net:50004",
           "wss://e.keff.org:50004", "wss://e2.keff.org:50004"]   # who the open page shares its watching out over: secure WebSockets a browser takes (README)


def watchlist(rows, said):
    """What the home page watches on its own: every output not known spent, the most interesting first.

    The page is whole in itself: for each it carries its script's hash, the
    transaction and output that made it, and the status the servers last
    gave the script (flag 1), so that a status other than that, on
    subscribing or after, is a spend to look into. One the tracker last saw
    spent in the mempool has flag 2 and is looked into whatever the servers
    say: the site carries no spend in the mempool, so the page finds it
    there itself, or in a block, or gone. What the tracker has found in a
    block is baked in here by the next build, and is never asked for
    again. (the bytes in base64, how many, how many carry a status)
    """
    live = sorted((r for r in rows if r["status"] == "unspent"),
                  key=lambda r: (not r.get("moving"), -r["value"], r["txid"], r["vout"]))
    pack, known = bytearray(), 0
    for r in live:
        status = said.get(r["scripthash"])
        known += status is not None
        pack += bytes.fromhex(r["scripthash"]) + bytes.fromhex(r["txid"]) + bytes([r["vout"], (2 if r.get("moving") else 1) if status else 0])
        pack += bytes.fromhex(status)[:8] if status else bytes(8)
    return base64.b64encode(bytes(pack)).decode("ascii"), {"n": len(live), "known": known}


def spend_list(rows):
    """Every first spend in a block for the home page, one to a line, the latest moved first: when the output was made, when it was moved, its
    value, the output, the spending transaction. As lists, for JSON. Spends in the mempool are not here: the page's own watching finds them."""
    out = [[r["created_time"], r["spend_time"], r["value"], f'{r["txid"][:12]}:{r["vout"]}', r["spend_txid"]] for r in rows if r["status"] == "spent"]
    return sorted(out, key=lambda x: x[1], reverse=True)


def listing(rows):
    """Every output for the Outputs page to filter: address, sats, block made in, time made, state, block spent in, time spent, the transaction that made it."""
    return [[r["address"], r["value"], r["created_height"], r["created_time"], r["status"], r["spend_height"] or 0, r["spend_time"] or 0, r["txid"]]
            for r in sorted(rows, key=lambda r: (r["created_height"], r["txid"], r["vout"]))]


def write(site, files):
    """`files` ({path: text}) under `site`; a file whose content is there already is left alone. (written, unchanged)"""
    written = same = 0
    for path, text in files.items():
        target = site / path
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() and target.stat().st_size == len(text.encode()) and target.read_bytes() == text.encode():
            same += 1
            continue
        part = target.with_name(target.name + ".part")
        part.write_text(text)
        part.replace(target)                       # whole at once: a page is never served half written
        written += 1
    return written, same


def build(starting, tracker, site, indexer=None):
    """Write the whole site from the record: (files, written, unchanged on disk).

    `indexer` is the indexers' answers beside the starting data, unless given.

    The pages and the style sheets are written out again and compared
    with what is there; a file already as it should be is left alone.
    There is no page per output: links to an output open the transaction
    that made it on mempool.space.
    """
    started = time.time()
    rows, meta, live = load(starting, tracker, indexer if indexer is not None else Path(starting).with_name("indexer.sqlite"))
    data = figures(rows, meta, live)
    here = Path(__file__).resolve().parent / "assets"
    blob, data["watch"] = watchlist(rows, live["said"])
    lines = json.dumps(spend_list(rows), separators=(",", ":"))
    assets = {f"assets/{name}": (here / name).read_text()
              for name in ("site.css", "site.js", "visit.js", "trollbox.js", "spends.js", "home.js", "flow.js", "outputs.js", "live.js")}
    site_pages.VERSION.clear()           # each page names its assets with their hashes, so that a new build is never drawn with old ones
    site_pages.VERSION.update({path.split("/", 1)[1]: hashlib.sha256(text.encode()).hexdigest()[:10] for path, text in assets.items()})
    key = Path(tracker).with_name("tracker-nostr.key") if tracker else None     # the tracker's nostr key: its events and heartbeat are trusted
    trusted = nostr.public_key(key) if key else None
    files = {"index.html": site_pages.spends({"explorer": EXPLORER, "watch": data["watch"], "servers": SERVERS, "tip": data["tracker"]["chain_tip"],
                                              "tracker": trusted}, lines, blob),
             "years.html": site_pages.years(data), "flow.html": site_pages.flow(data), "about.html": site_pages.about(dict(data, servers=SERVERS)),
             "outputs.html": site_pages.outputs(dict(data, outputs=listing(rows)))}
    files.update(assets)
    old = site / "o"                     # the page per address that the site once had: no longer written, and taken away
    if old.is_dir():
        shutil.rmtree(old)
    written, same = write(site, files)
    spent, never, moving = data["totals"]["spent"], data["totals"]["unspent"], sum(1 for r in rows if r.get("moving"))
    log.info("the site: %d outputs, %d spent, %d never spent (%d of them spent in the mempool, left to the page), %d flagged; %d files: %d written, "
             "%d already as they are, in %.1f s", len(rows), spent, never, moving, data["totals"]["flagged"], len(files), written, same, time.time() - started)
    return len(files), written, same


def main():
    here = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--starting", type=Path, default=here / "data" / "starting.sqlite")
    parser.add_argument("--tracker", type=Path, default=here / "data" / "tracker.sqlite")
    parser.add_argument("--no-tracker", action="store_true", help="from the starting data alone")
    parser.add_argument("--indexer", type=Path,
                        help="the indexers' answers the starting data was built from (beside the starting data, unless given): where the tracker "
                             "has not yet heard a watched script, the status its history had there is what the home page carries")
    parser.add_argument("--site", type=Path, default=here / "site")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stdout)
    count, written, same = build(args.starting, None if args.no_tracker else args.tracker, args.site, args.indexer)
    print(f"{count:,} files in {args.site}, {written:,} written, {same:,} already as they are")


if __name__ == "__main__":
    main()
