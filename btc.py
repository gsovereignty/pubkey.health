"""Minimal Bitcoin block and transaction parsing.

Just enough to read raw blocks and label output scripts: no script
execution, no verification.
"""
import hashlib
from typing import NamedTuple

MAGIC_MAINNET = bytes.fromhex("f9beb4d9")
MAX_BLOCK_SIZE = 4_000_000
BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
BECH32_CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
BECH32M_CONST = 0x2BC830A3

# Block 100,409 is the last one stamped 2010 (2010-12-31 23:54:50 UTC); the
# next block is stamped 2011-01-01. Checked against the mempool.space API.
CUTOFF_HEIGHT = 100_409


class Tx(NamedTuple):
    txid: str                       # display order (big-endian hex)
    inputs: list                    # (prev_txid in block byte order, vout)
    outputs: list                   # (value in sats, script_pubkey bytes)
    coinbase: bool


class Block(NamedTuple):
    hash: str                       # display order
    prev_hash: str                  # display order
    time: int                       # block timestamp, seconds since epoch
    txs: list


def dsha256(data):
    return hashlib.sha256(hashlib.sha256(data).digest()).digest()


def read_varint(buf, pos):
    prefix = buf[pos]
    if prefix < 0xFD:
        return prefix, pos + 1
    width = {0xFD: 2, 0xFE: 4, 0xFF: 8}[prefix]
    return int.from_bytes(buf[pos + 1:pos + 1 + width], "little"), pos + 1 + width


def parse_tx(buf, pos):
    """Parse one transaction at buf[pos]; returns (Tx, end)."""
    start = pos
    pos += 4  # version
    segwit = buf[pos] == 0 and buf[pos + 1] == 1
    if segwit:
        pos += 2  # marker, flag
    n_inputs, pos = read_varint(buf, pos)
    inputs = []
    for _ in range(n_inputs):
        inputs.append((buf[pos:pos + 32], int.from_bytes(buf[pos + 32:pos + 36], "little")))
        pos += 36
        script_len, pos = read_varint(buf, pos)
        pos += script_len + 4  # scriptSig, sequence
    n_outputs, pos = read_varint(buf, pos)
    outputs = []
    for _ in range(n_outputs):
        value = int.from_bytes(buf[pos:pos + 8], "little")
        pos += 8
        script_len, pos = read_varint(buf, pos)
        outputs.append((value, buf[pos:pos + script_len]))
        pos += script_len
    body_end = pos
    coinbase = bool(inputs) and inputs[0][0] == b"\x00" * 32
    if segwit:
        pos = skip_witness(buf, pos, n_inputs)
    pos += 4  # locktime
    if segwit:  # the txid commits to version, inputs, outputs and locktime only
        txid = dsha256(buf[start:start + 4] + buf[start + 6:body_end] + buf[pos - 4:pos])
    else:
        txid = dsha256(buf[start:pos])
    return Tx(txid[::-1].hex(), inputs, outputs, coinbase), pos


def skip_witness(buf, pos, n_inputs):
    """Step over the witness stack of every input; returns where the locktime starts."""
    for _ in range(n_inputs):
        n_items, pos = read_varint(buf, pos)
        for _ in range(n_items):
            item_len, pos = read_varint(buf, pos)
            pos += item_len
    return pos


def scan_block(raw, tracked):
    """Find the transactions of a raw block that spend an outpoint in `tracked`.

    `tracked` is keyed by the 36 bytes an input carries for the output it
    spends (txid in block byte order, then the output index), as in
    watcher.py. Every transaction is walked input by input, but only the
    ones with a hit are hashed and parsed in full, which is what makes this
    cheaper than parse_block. Returns [(Tx, [36-byte outpoints])] in block
    order.
    """
    n_txs, pos = read_varint(raw, 80)
    if n_txs > 100_000:
        raise ValueError("implausible transaction count")
    hits = []
    for _ in range(n_txs):
        start = pos
        pos += 4  # version
        segwit = raw[pos] == 0 and raw[pos + 1] == 1
        if segwit:
            pos += 2
        n_inputs, pos = read_varint(raw, pos)
        found = []
        for _ in range(n_inputs):
            end = pos + 36
            if raw[pos:end] in tracked:
                found.append(raw[pos:end])
            script_len, pos = read_varint(raw, end)
            pos += script_len + 4  # scriptSig, sequence
        n_outputs, pos = read_varint(raw, pos)
        for _ in range(n_outputs):
            script_len, pos = read_varint(raw, pos + 8)
            pos += script_len
        if segwit:
            pos = skip_witness(raw, pos, n_inputs)
        pos += 4  # locktime
        if found:
            tx, end = parse_tx(raw, start)
            if end != pos:
                raise ValueError("transactions disagree about where they end")
            hits.append((tx, found))
    if pos != len(raw):
        raise ValueError(f"block has {len(raw) - pos} trailing bytes")
    return hits


def parse_block(raw):
    """Parse a raw block (80-byte header followed by its transactions)."""
    if len(raw) < 80:
        raise ValueError("block shorter than a header")
    n_txs, pos = read_varint(raw, 80)
    if n_txs > 100_000:
        raise ValueError("implausible transaction count")
    txs = []
    for _ in range(n_txs):
        tx, pos = parse_tx(raw, pos)
        txs.append(tx)
    if pos != len(raw):
        raise ValueError(f"block has {len(raw) - pos} trailing bytes")
    header = raw[:80]
    return Block(dsha256(header)[::-1].hex(), header[4:36][::-1].hex(),
                 int.from_bytes(header[68:72], "little"), txs)


def iter_block_bytes(path):
    """Yield raw blocks from a Bitcoin Core blk*.dat file, skipping its zero padding.

    The magic bytes can occur inside transaction data, so every candidate is
    handed to `parse_block` by the caller, which rejects the false positives.
    """
    with open(path, "rb") as f:
        data = f.read()
    pos = 0
    while True:
        pos = data.find(MAGIC_MAINNET, pos)
        if pos < 0 or pos + 8 > len(data):
            return
        size = int.from_bytes(data[pos + 4:pos + 8], "little")
        end = pos + 8 + size
        if 80 <= size <= MAX_BLOCK_SIZE and end <= len(data):
            yield data[pos + 8:end]
            pos = end
        else:
            pos += 1


def hash160(data):
    return hashlib.new("ripemd160", hashlib.sha256(data).digest()).digest()


def base58check(payload):
    data = payload + dsha256(payload)[:4]
    number = int.from_bytes(data, "big")
    text = ""
    while number:
        number, remainder = divmod(number, 58)
        text = BASE58_ALPHABET[remainder] + text
    return "1" * (len(data) - len(data.lstrip(b"\x00"))) + text


def bech32_polymod(values):
    generator = (0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3)
    chk = 1
    for value in values:
        top = chk >> 25
        chk = (chk & 0x1FFFFFF) << 5 ^ value
        for i in range(5):
            chk ^= generator[i] if ((top >> i) & 1) else 0
    return chk


def bech32_hrp_expand(hrp):
    return [ord(c) >> 5 for c in hrp] + [0] + [ord(c) & 31 for c in hrp]


def bech32_create_checksum(hrp, data, const):
    values = bech32_hrp_expand(hrp) + data
    polymod = bech32_polymod(values + [0, 0, 0, 0, 0, 0]) ^ const
    return [(polymod >> 5 * (5 - i)) & 31 for i in range(6)]


def bech32_encode(hrp, data, const):
    combined = data + bech32_create_checksum(hrp, data, const)
    return hrp + "1" + "".join(BECH32_CHARSET[d] for d in combined)


def convertbits(data, frombits, tobits):
    acc, bits = 0, 0
    ret = []
    maxv, max_acc = (1 << tobits) - 1, (1 << (frombits + tobits - 1)) - 1
    for value in data:
        acc = ((acc << frombits) | value) & max_acc
        bits += frombits
        while bits >= tobits:
            bits -= tobits
            ret.append((acc >> bits) & maxv)
    if bits:
        ret.append((acc << (tobits - bits)) & maxv)
    return ret


def segwit_addr(hrp, witver, witprog):
    const = 1 if witver == 0 else BECH32M_CONST
    return bech32_encode(hrp, [witver] + convertbits(witprog, 8, 5), const)


def address_for_script(script):
    """Return (type, address) for an output script, using explorer type names.

    `address` is None where no single address applies (multisig, data, unusual
    scripts). Types match mempool.space's `scriptpubkey_type` values.
    """
    n = len(script)
    if n in (35, 67) and script[0] == n - 2 and script[-1] == 0xAC and script[1] in (2, 3, 4, 6, 7):
        return "p2pk", base58check(b"\x00" + hash160(script[2:-1]))
    if n == 25 and script[:3] == b"\x76\xa9\x14" and script[23:] == b"\x88\xac":
        return "p2pkh", base58check(b"\x00" + script[3:23])
    if n == 23 and script[:2] == b"\xa9\x14" and script[-1] == 0x87:
        return "p2sh", base58check(b"\x05" + script[2:22])
    if n == 22 and script[:2] == b"\x00\x14":
        return "v0_p2wpkh", segwit_addr("bc", 0, script[2:])
    if n == 34 and script[:2] == b"\x00\x20":
        return "v0_p2wsh", segwit_addr("bc", 0, script[2:])
    if n == 34 and script[:2] == b"\x51\x20":
        return "v1_p2tr", segwit_addr("bc", 1, script[2:])
    if n >= 37 and script[-1] == 0xAE and 0x51 <= script[-2] <= 0x60 and 0x51 <= script[0] <= 0x60:
        return "multisig", None
    if script[:1] == b"\x6a":
        return "op_return", None
    return "other", None
