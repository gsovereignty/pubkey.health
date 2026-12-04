"""Check a spend without a node: from the bytes alone.

A server's word settles what is unspent, and the site says so. A spend a
server reports is published only if this code confirms all four:

1. the transaction has the output among its inputs;
2. the merkle branch places the transaction in the block;
3. each header names the one before it;
4. each header meets its own difficulty target.

For 3 and 4 to hold all the way down, and not only back to some hash a
server handed over, the headers are kept from the genesis block on
(Chain): a header is taken on record only when it names the one before
it, is mined to the target it carries, and carries the target the rule
gives it (the limit at first, then the block before's, scaled at every
adjustment by how long the last 2,016 blocks took). Without that last
part a chain of blocks mined at the easiest target would pass.
"""
import threading
from typing import NamedTuple

import btc

GENESIS = "000000000019d6689c085ae165831e934ff763ae46a2a6c172b3f1b60a8ce26f"
LIMIT = 0x1D00FFFF                     # the proof-of-work limit, as bits: what blocks 1 to 2015 carry
RETARGET = 2016                        # blocks between difficulty adjustments
SPACING = 14 * 24 * 60 * 60            # the fortnight they are meant to take


class ProofError(Exception):
    """A check failed; the message says which and how."""


class Header(NamedTuple):
    hash: str           # display order
    prev: str
    merkle: str         # the merkle root of the block's transactions
    time: int           # the block's timestamp
    bits: int


def read_header(raw):
    """The 80 bytes of a block header, taken apart."""
    if len(raw) != 80:
        raise ProofError(f"a header is 80 bytes, not {len(raw)}")
    return Header(btc.dsha256(raw)[::-1].hex(), raw[4:36][::-1].hex(), raw[36:68][::-1].hex(),
                  int.from_bytes(raw[68:72], "little"), int.from_bytes(raw[72:76], "little"))


def target(bits):
    """The number a block's hash must not exceed, from the compact form the header carries."""
    exponent, mantissa = bits >> 24, bits & 0x007FFFFF
    if exponent <= 3:
        return mantissa >> 8 * (3 - exponent)
    return mantissa << 8 * (exponent - 3)


def compact(number):
    """The compact form of a target, as a block header carries it."""
    exponent = (number.bit_length() + 7) // 8
    if exponent <= 3:
        mantissa, exponent = number << 8 * (3 - exponent), 3
    else:
        mantissa = number >> 8 * (exponent - 3)
    if mantissa & 0x00800000:      # the sign bit: the mantissa has grown into it
        mantissa, exponent = mantissa >> 8, exponent + 1
    return exponent << 24 | mantissa


def meets(raw):
    """Is the header mined to the target it carries?"""
    return int.from_bytes(btc.dsha256(raw), "little") <= target(int.from_bytes(raw[72:76], "little"))


def prescribed(height, prev_bits, earlier, latest, limit=LIMIT):
    """The bits block `height` has to carry.

    Up to the first adjustment it is the proof-of-work limit; then the
    block before's until the next adjustment, where it is that target
    scaled by how long the last 2,016 blocks took (`earlier` and `latest`
    are the timestamps of the first and the last of them), kept to between
    a quarter and four fortnights, and never past the limit.
    """
    if height < RETARGET:
        return limit
    if height % RETARGET:
        return prev_bits
    span = min(max(latest - earlier, SPACING // 4), SPACING * 4)
    return compact(min(target(prev_bits) * span // SPACING, target(limit)))


def merkle_root(txid, pos, branch):
    """The root a merkle branch leads to from one transaction.

    `branch` is what a server hands over, in display order, so each item
    is reversed before hashing, as is the leaf.
    """
    node = bytes.fromhex(txid)[::-1]
    for item in branch:
        other = bytes.fromhex(item)[::-1]
        node = btc.dsha256(node + other if pos % 2 == 0 else other + node)
        pos //= 2
    if pos:
        raise ProofError(f"{pos} is left of the position after {len(branch)} branch items: the branch is too short")
    return node[::-1].hex()


def spends(tx_hex, outpoint):
    """(the transaction's id, whether it has the output among its inputs)."""
    txid, vout = outpoint
    raw = bytes.fromhex(tx_hex)
    tx, end = btc.parse_tx(raw, 0)
    if end != len(raw):
        raise ProofError("the transaction does not end where it should")
    return tx.txid, any(prev[::-1].hex() == txid and v == vout for prev, v in tx.inputs)


def prove(tx_hex, outpoint, branch, chain):
    """The four checks for a spend the servers say is in a block: what they rest on, or ProofError.

    `branch` is a server's answer to blockchain.transaction.get_merkle
    for the spending transaction. The block is taken from the headers on
    record, which passed 3 and 4 when they were taken on.
    """
    txid, vout = outpoint
    spend_txid, has = spends(tx_hex, (txid, vout))
    if not has:
        raise ProofError(f"{spend_txid} does not spend {txid}:{vout}")
    height = branch.get("block_height", branch.get("height"))      # a server's answer, or what an event keeps
    if not isinstance(height, int) or height < 1 or height > chain.height():
        raise ProofError(f"block {height} is not on the chain on record")
    if merkle_root(spend_txid, branch["pos"], branch["merkle"]) != chain.header(height).merkle:
        raise ProofError(f"the merkle branch does not lead to the root of block {height}")
    return {"tx": tx_hex, "merkle": branch["merkle"], "pos": branch["pos"], "height": height,
            "block_hash": chain.header(height).hash, "block_time": chain.header(height).time}


class Chain:
    """The block headers on record, from the genesis block, none taken on unchecked.

    Several threads may share one: all its calls are serialised on `lock`,
    and `db` is the connection they all use.
    """

    def __init__(self, db, lock=None, genesis=GENESIS, limit=LIMIT):
        self.db, self.lock, self.genesis, self.limit = db, lock or threading.Lock(), genesis, limit
        with self.lock:
            db.execute("CREATE TABLE IF NOT EXISTS headers (height INTEGER PRIMARY KEY, hash TEXT NOT NULL UNIQUE, raw BLOB NOT NULL)")
            db.commit()

    def height(self):
        """Of the last header on record; -1 when none is."""
        with self.lock:
            top = self.db.execute("SELECT max(height) FROM headers").fetchone()[0]
        return -1 if top is None else top

    def on_record(self, height):
        with self.lock:
            return self.db.execute("SELECT 1 FROM headers WHERE height=?", (height,)).fetchone() is not None

    def raw(self, height):
        with self.lock:
            row = self.db.execute("SELECT raw FROM headers WHERE height=?", (height,)).fetchone()
        if row is None:
            raise ProofError(f"block {height} is not on the chain on record")
        return row[0]

    def header(self, height):
        return read_header(self.raw(height))

    def check(self, start, raws):
        """Check `raws`, the headers of blocks `start` onward, against each other and the block before.

        Returns their hashes. Nothing is taken on record here.
        """
        if start < 0 or (start and not self.on_record(start - 1)):
            raise ProofError(f"block {start - 1} is not on the chain on record")
        before = lambda k: raws[k - start] if k >= start else self.raw(k)  # noqa: E731   block k: among these, or on record
        hashes = []
        for height, raw in enumerate(raws, start):
            header = read_header(raw)
            if height == 0:
                if header.hash != self.genesis:
                    raise ProofError("the first block is not the genesis block")
            else:
                if header.prev != read_header(before(height - 1)).hash:
                    raise ProofError(f"block {height} does not name block {height - 1}")
                if not meets(raw):
                    raise ProofError(f"block {height} falls short of its target")
                want = prescribed(height, read_header(before(height - 1)).bits,
                                  read_header(before(height - RETARGET)).time if height >= RETARGET else 0,
                                  read_header(before(height - 1)).time, self.limit)
                if header.bits != want:
                    raise ProofError(f"block {height} claims a target the rule does not give it")
            hashes.append(header.hash)
        return hashes

    def take(self, start, raws):
        """Take checked headers on record, in place of whatever stood at block `start` and above."""
        hashes = self.check(start, raws)
        with self.lock:
            self.db.execute("DELETE FROM headers WHERE height >= ?", (start,))
            self.db.executemany("INSERT INTO headers VALUES (?,?,?)", [
                (height, hash_, raw) for height, hash_, raw in zip(range(start, start + len(raws)), hashes, raws)])
            self.db.commit()
        return hashes

    def extend(self, raws):
        """Take checked headers on after the last one on record."""
        return self.take(self.height() + 1, raws)
