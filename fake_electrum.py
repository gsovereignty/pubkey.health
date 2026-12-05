"""A stand-in Electrum server for the tests: a small chain of its own, mined on the spot.

test_tracker.py starts two or three of these on the loopback, in plain TCP.
They share a World — the blocks, the transactions and each script's
history — answer the calls the tracker makes, and push what a real server
pushes: a script's new status, a new block header. Each can be told to
misbehave (its `config`): drop the line after each answer (`drop`), ask to
be left alone (`notice`), hand over a merkle branch or a run of headers
of someone's choosing, or a history that lags (`merkle`, `headers`,
`history`: functions).
"""
import hashlib
import json
import socket
import socketserver
import ssl
import threading

import btc
import proof
from electrum_lookup import scripthash

LIMIT = 0x207FFFFF           # the easiest target a header can carry: about every other nonce will do
BASE_TIME = 1_231_000_000


def varint(n):
    if n < 0xFD:
        return bytes([n])
    if n <= 0xFFFF:
        return b"\xfd" + n.to_bytes(2, "little")
    return b"\xfe" + n.to_bytes(4, "little")


def make_tx(inputs, outputs, locktime=0):
    """A legacy transaction: `inputs` are (prev txid in display order, vout), `outputs` (sats, script)."""
    raw = (1).to_bytes(4, "little") + varint(len(inputs))
    for txid, vout in inputs:
        raw += bytes.fromhex(txid)[::-1] + vout.to_bytes(4, "little") + b"\x00" + b"\xff\xff\xff\xff"   # no scriptSig, the final sequence
    raw += varint(len(outputs))
    for sats, script in outputs:
        raw += sats.to_bytes(8, "little") + varint(len(script)) + script
    return raw + locktime.to_bytes(4, "little")


def coinbase(height, script=b"\x51"):
    """The first transaction of a block: its input names no output, and carries the height."""
    raw = (1).to_bytes(4, "little") + varint(1) + b"\x00" * 32 + b"\xff\xff\xff\xff" + varint(5) + b"\x03" + height.to_bytes(3, "little") + b"\xff\xff\xff\xff"
    raw += varint(1) + (50 * 10 ** 8).to_bytes(8, "little") + varint(len(script)) + script
    return raw + b"\x00" * 4


def levels(txids):
    """The merkle tree of a block, level by level, in the byte order blocks hash in."""
    tree, level = [], [bytes.fromhex(t)[::-1] for t in txids]
    while True:
        tree.append(list(level))
        if len(level) == 1:
            return tree
        if len(level) % 2:
            level.append(level[-1])
        level = [btc.dsha256(level[i] + level[i + 1]) for i in range(0, len(level), 2)]


def merkle_root(txids):
    return levels(txids)[-1][0]


def merkle_branch(txids, pos):
    """What a server hands over for the transaction at `pos`: each level's other side, in display order."""
    branch = []
    for level in levels(txids)[:-1]:
        branch.append(level[pos ^ 1 if pos ^ 1 < len(level) else pos][::-1].hex())
        pos //= 2
    return branch


def mine(prev, merkle, time, bits=LIMIT):
    """A header mined to its target: the first nonce that will do."""
    for nonce in range(1 << 32):
        raw = (1).to_bytes(4, "little") + prev + merkle + time.to_bytes(4, "little") + bits.to_bytes(4, "little") + nonce.to_bytes(4, "little")
        if proof.meets(raw):
            return raw
    raise AssertionError("no nonce found")


class World:
    """What the stand-in servers know: a chain of blocks, its transactions, and each script's history.

    A transaction added with no height is in the mempool; mining a block
    with it moves it to the block's height, as a server's history does.
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.txs, self.scripts, self.where = {}, {}, {}      # transaction → raw; transaction → its outputs' scripts; transaction → the scripts whose history holds it
        self.history, self.headers, self.blocks, self.servers = {}, [], [], []
        genesis = mine(b"\x00" * 32, merkle_root([btc.parse_tx(coinbase(0), 0)[0].txid]), BASE_TIME)
        self.headers.append(genesis)
        self.blocks.append([btc.parse_tx(coinbase(0), 0)[0].txid])
        self.genesis = btc.dsha256(genesis)[::-1].hex()

    def status(self, scripthash):
        """What a subscription returns: a hash over the script's history."""
        entries = "".join(f"{e['tx_hash']}{e['height'] & 0xFFFFFFFF:08x}" for e in self.history.get(scripthash, []))
        return hashlib.sha256(entries.encode()).hexdigest()

    def add(self, raw):
        """A transaction to the mempool: the history of every script it touches gains it at height 0.

        As a server's history does, that is the script of each output it
        makes (its funding, first of all) and of each output it spends.
        """
        tx = btc.parse_tx(raw, 0)[0]
        self.txs[tx.txid] = raw
        self.scripts[tx.txid] = [scripthash(script) for _, script in tx.outputs]
        self.where[tx.txid] = set()
        for prev, vout in tx.inputs:
            self.where[tx.txid].update(self.scripts.get(prev[::-1].hex(), [])[vout:vout + 1])
        self.where[tx.txid].update(self.scripts[tx.txid])
        for scripthash_ in self.where[tx.txid]:
            self.history.setdefault(scripthash_, []).append({"tx_hash": tx.txid, "height": 0})
        return tx.txid

    def mine(self, txids=(), announce=True):
        """A block with `txids` on top of the chain; its header, and the status of every script it moved, are pushed."""
        with self.lock:
            height = len(self.headers)
            block = [btc.parse_tx(coinbase(height), 0)[0].txid] + list(txids)
            self.headers.append(mine(btc.dsha256(self.headers[-1]), merkle_root(block), BASE_TIME + 600 * height))
            self.blocks.append(block)
            moved = set()
            for txid in txids:
                for scripthash_ in self.where.get(txid, ()):
                    for entry in self.history[scripthash_]:
                        if entry["tx_hash"] == txid:
                            entry["height"] = height
                            moved.add(scripthash_)
        if announce:
            self.push_header()
            for scripthash_ in moved:
                self.push_status(scripthash_)
        return height

    def forget(self, txid):
        """A transaction leaves the mempool unspent: out of the history, and the status of its scripts pushed."""
        with self.lock:
            touched = self.where.pop(txid, ())
            for scripthash_ in touched:
                self.history[scripthash_] = [e for e in self.history[scripthash_] if e["tx_hash"] != txid]
        for scripthash_ in touched:
            self.push_status(scripthash_)

    def reorganise(self, fork, txids=()):
        """The blocks above `fork` leave the chain, and another is mined at `fork + 1` holding `txids`.

        A transaction of a dropped block that is not in the new one leaves
        the history altogether.
        """
        with self.lock:
            dropped = [tx for block in self.blocks[fork + 1:] for tx in block[1:]]
            self.headers, self.blocks = self.headers[:fork + 1], self.blocks[:fork + 1]
            gone, touched = [tx for tx in dropped if tx not in txids], set()
            for tx in gone:
                for scripthash_ in self.where.pop(tx, ()):
                    self.history[scripthash_] = [e for e in self.history[scripthash_] if e["tx_hash"] != tx]
                    touched.add(scripthash_)
        self.mine(txids)
        for scripthash_ in touched:
            self.push_status(scripthash_)

    def push_header(self):
        with self.lock:
            tip = {"height": len(self.headers) - 1, "hex": self.headers[-1].hex()}
        for server in self.servers:
            server.push("blockchain.headers.subscribe", [tip])

    def push_status(self, scripthash):
        """The script's status, as each server sees it, to every line subscribed to it."""
        for server in self.servers:
            server.push("blockchain.scripthash.subscribe", [scripthash, None])


class FakeElectrum(socketserver.BaseRequestHandler):
    """One line to a stand-in server. Everything it is asked goes into `server.asked`."""

    def handle(self):
        server, world = self.server, self.server.world
        if server.config.get("tls"):          # as the public servers do: TLS on the line
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(*server.config["tls"])
            self.request = context.wrap_socket(self.request, server_side=True)
        self.subs, self.heads = set(), False
        server.clients.add(self)
        try:
            source = self.request.makefile("rb")
            while True:
                try:
                    line = source.readline()
                except OSError:                  # the line was dropped from the other end: as a server, it says nothing of it
                    return
                if not line:
                    return
                items = json.loads(line)
                many = isinstance(items, list)
                items = items if many else [items]
                with world.lock:
                    if server.config.get("notice"):
                        self.send({"jsonrpc": "2.0", "error": {"code": -32000, "message": server.config["notice"]}})
                        return
                    replies = [dict(jsonrpc="2.0", id=r["id"], **self.answer(r["method"], r["params"])) for r in items]
                    server.asked.extend((r["method"], tuple(str(p) for p in r["params"])) for r in items)
                if server.config.get("silent"):  # a server that has stopped answering, with the line still open
                    continue
                self.send(replies if many else replies[0])
                if server.config.get("drop"):
                    return
        finally:
            server.clients.discard(self)

    def send(self, message):
        with self.server.writing:
            self.request.sendall(json.dumps(message).encode() + b"\n")

    def answer(self, method, params):
        world, config = self.server.world, self.server.config
        if method == "server.version":
            return {"result": [f"FakeElectrum {self.server.label}", "1.4"]}
        if method == "server.features":
            return {"result": {"genesis_hash": world.genesis, "server_version": f"fake {self.server.label}"}}
        if method == "server.ping":
            return {"result": None}
        if method == "blockchain.headers.subscribe":
            self.heads = True
            return {"result": {"height": len(world.headers) - 1, "hex": world.headers[-1].hex()}}
        if method == "blockchain.scripthash.subscribe":
            self.subs.add(params[0])
            return {"result": self.server.view(params[0])}
        if method == "blockchain.scripthash.get_history":
            entries = world.history.get(params[0], [])
            return {"result": config["history"](params[0], entries) if config.get("history") else entries}
        if method == "blockchain.transaction.get":
            raw = world.txs.get(params[0])
            return {"result": raw.hex()} if raw else {"error": {"code": -32000, "message": "no such transaction"}}
        if method == "blockchain.transaction.get_merkle":
            txid, height = params
            block = world.blocks[height]
            answer = {"block_height": height, "merkle": merkle_branch(block, block.index(txid)), "pos": block.index(txid)}
            return {"result": config["merkle"](answer) if config.get("merkle") else answer}
        if method == "blockchain.block.header":
            return {"result": world.headers[params[0]].hex()}
        if method == "blockchain.block.headers":
            start, count = params
            raws = world.headers[start:start + count]
            if config.get("headers"):
                raws = config["headers"](start, raws)
            return {"result": {"hex": "".join(r.hex() for r in raws), "count": len(raws), "max": 2016}}
        return {"error": {"code": -32601, "message": f"unknown method {method}"}}


class FakeServer(socketserver.ThreadingTCPServer):
    allow_reuse_address, daemon_threads = True, True

    def __init__(self, world, label, config):
        super().__init__(("127.0.0.1", 0), FakeElectrum)
        self.world, self.label, self.config, self.clients = world, label, config, set()
        self.writing, self.asked = threading.Lock(), []
        self.name = f"127.0.0.1:{self.server_address[1]}"
        world.servers.append(self)

    def view(self, scripthash):
        """What this server says of a script's status: from the history it tells, which may lag."""
        entries = self.world.history.get(scripthash, [])
        if self.config.get("history"):
            entries = self.config["history"](scripthash, entries)
        return hashlib.sha256("".join(f"{e['tx_hash']}{e['height'] & 0xFFFFFFFF:08x}" for e in entries).encode()).hexdigest()

    def push(self, method, params):
        """What a real server pushes, to every line that subscribed to it."""
        for client in list(self.clients):
            if method == "blockchain.scripthash.subscribe" and params[0] not in client.subs:
                continue
            if method == "blockchain.headers.subscribe" and not client.heads:
                continue
            if method == "blockchain.scripthash.subscribe":
                params = [params[0], self.view(params[0])]
            client.send({"jsonrpc": "2.0", "method": method, "params": params})

    def disconnect(self):
        """Every line to this server is lost, as a server going down loses them."""
        for client in list(self.clients):
            try:
                client.request.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def asked_for(self, *needles):
        return [asked for asked in self.asked if any(needle in " ".join([asked[0], *asked[1]]) for needle in needles)]


def start(world, label, **config):
    """A stand-in server on the loopback: (how to name it, the server)."""
    server = FakeServer(world, label, config)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server.name, server
