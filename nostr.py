"""The tracker on nostr: the same spend events the pages publish, under a key of its own that the pages trust, and a heartbeat.

A spend the tracker records (in the mempool, or in a block) goes out exactly as a page sends one (live.js): kind 30078 (NIP-78), `d`
pubkey.health:spend:<txid>:<vout>, `t` pubkey-health-spend, `spend` the spending transaction, `height` its block (0 in the mempool), and
12 bits of proof of work (NIP-13). The one difference is the key: the tracker's is kept in data/tracker-nostr.key and its public half is
written into the pages by build_site.py, so a page can tell the tracker's events from anyone's.

While the tracker has every watched output subscribed, it also sends a heartbeat now and then: kind 30078, `d` pubkey.health:heartbeat
(a relay keeps only the latest), `t` pubkey-health-heartbeat, `tip` the block it is at, `watched` how many outputs. A page that hears a
recent one, signed with the tracker's key, knows the outputs are being watched without first subscribing them all itself.

Everything here is the standard library: BIP-340 Schnorr over secp256k1, and a WebSocket client just big enough to connect to a relay,
send events, read its OK and close, as visit.js does in the browser.
"""
import base64
import hashlib
import json
import logging
import os
import queue
import secrets
import socket
import ssl
import struct
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

log = logging.getLogger("nostr")

RELAYS = ["wss://nos.lol", "wss://relay.primal.net", "wss://nostr.mom", "wss://relay.snort.social", "wss://offchain.pub",
          "wss://nostr.bitcoiner.social", "wss://nostr.data.haus"]        # the pages' own (live.js)
KIND, WORK = 30078, 12
SPEND_TAG, SPEND_PREFIX = "pubkey-health-spend", "pubkey.health:spend:"
BEAT_TAG, BEAT_D = "pubkey-health-heartbeat", "pubkey.health:heartbeat"
HEARTBEAT = 60                      # seconds between heartbeats; a page counts one as recent for five minutes
WAIT = 10                           # seconds to wait for a relay

# secp256k1 and BIP-340
P = 2 ** 256 - 2 ** 32 - 977
N = 0xfffffffffffffffffffffffffffffffebaaedce6af48a03bbfd25e8cd0364141
G = (0x79be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798, 0x483ada7726a3c4655da4fbfc0e1108a8fd17b448a68554199c47d08ffb10d4b8)


def _add(a, b):
    if a is None:
        return b
    if b is None:
        return a
    if a[0] == b[0] and (a[1] + b[1]) % P == 0:
        return None
    if a == b:
        lam = 3 * a[0] * a[0] * pow(2 * a[1], P - 2, P) % P
    else:
        lam = (b[1] - a[1]) * pow(b[0] - a[0], P - 2, P) % P
    x = (lam * lam - a[0] - b[0]) % P
    return x, (lam * (a[0] - x) - a[1]) % P


def _mul(k, point=G):
    r = None
    while k:
        if k & 1:
            r = _add(r, point)
        point, k = _add(point, point), k >> 1
    return r


def _tagged(tag, *parts):
    t = hashlib.sha256(tag.encode()).digest()
    return hashlib.sha256(t + t + b"".join(parts)).digest()


def _b32(n):
    return n.to_bytes(32, "big")


def xonly(secret):
    """The public key (hex, x only) of a secret key (int)."""
    return _b32(_mul(secret)[0]).hex()


def sign(message, secret, aux=None):
    """BIP-340: the 64-byte signature of a 32-byte message."""
    point = _mul(secret)
    d = secret if point[1] % 2 == 0 else N - secret
    aux = aux if aux is not None else secrets.token_bytes(32)
    masked = _b32(d ^ int.from_bytes(_tagged("BIP0340/aux", aux), "big"))
    k0 = int.from_bytes(_tagged("BIP0340/nonce", masked, _b32(point[0]), message), "big") % N
    if k0 == 0:
        raise ValueError("nonce is zero")
    r = _mul(k0)
    k = k0 if r[1] % 2 == 0 else N - k0
    e = int.from_bytes(_tagged("BIP0340/challenge", _b32(r[0]), _b32(point[0]), message), "big") % N
    return _b32(r[0]) + _b32((k + e * d) % N)


def verify(pubkey_hex, message, sig):
    """BIP-340 verification (used by the tests)."""
    x = int(pubkey_hex, 16)
    if x >= P:
        return False
    y = pow((x ** 3 + 7) % P, (P + 1) // 4, P)
    if (y * y) % P != (x ** 3 + 7) % P:
        return False
    point = (x, y if y % 2 == 0 else P - y)
    r, s = int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big")
    if r >= P or s >= N:
        return False
    e = int.from_bytes(_tagged("BIP0340/challenge", sig[:32], bytes.fromhex(pubkey_hex), message), "big") % N
    R = _add(_mul(s), _mul(N - e, point))
    return R is not None and R[1] % 2 == 0 and R[0] == r


def load_key(path, make=False):
    """The tracker's secret key (int) from its file: made, readable by its owner alone, if there is none and make is set; else None."""
    path = Path(path)
    if path.exists():
        secret = int(path.read_text().strip(), 16)
        if not 0 < secret < N:
            raise ValueError(f"{path}: not a secret key")
        return secret
    if not make:
        return None
    secret = 0
    while not 0 < secret < N:
        secret = int.from_bytes(secrets.token_bytes(32), "big")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(f"{secret:064x}\n")
    return secret


def public_key(path):
    """The tracker's public key (hex) from its key file, or None if there is none yet."""
    secret = load_key(path)
    return xonly(secret) if secret else None


# events

def _serial(e):
    return json.dumps([0, e["pubkey"], e["created_at"], e["kind"], e["tags"], e["content"]], separators=(",", ":"), ensure_ascii=False)


def _zeros(digest):
    n = 0
    for byte in digest:
        if byte:
            return n + 8 - byte.bit_length()
        n += 8
    return n


def make_event(secret, kind, tags, content="", work=0, created_at=None):
    e = {"pubkey": xonly(secret), "created_at": int(created_at or time.time()), "kind": kind, "content": content}
    nonce = 0
    while True:
        e["tags"] = tags + ([["nonce", str(nonce), str(work)]] if work else [])
        digest = hashlib.sha256(_serial(e).encode()).digest()
        if _zeros(digest) >= work:
            break
        nonce += 1
    e["id"] = digest.hex()
    e["sig"] = sign(digest, secret).hex()
    return e


def spend_event(secret, txid, vout, spend_txid, height):
    """A spend, as a page publishes it (live.js event()): the same tags, the same work."""
    return make_event(secret, KIND, [["d", f"{SPEND_PREFIX}{txid}:{vout}"], ["t", SPEND_TAG], ["spend", spend_txid],
                                     ["height", str(max(0, int(height or 0)))]], work=WORK)


def heartbeat_event(secret, tip, watched):
    return make_event(secret, KIND, [["d", BEAT_D], ["t", BEAT_TAG], ["tip", str(int(tip))], ["watched", str(int(watched))]])


# a relay, the little of WebSocket it takes

class Relay:
    def __init__(self, url, wait=WAIT):
        self.url, self.wait, self.sock, self.buffer = url, wait, None, b""

    def __enter__(self):
        u = urlparse(self.url)
        port = u.port or (443 if u.scheme == "wss" else 80)
        raw = socket.create_connection((u.hostname, port), timeout=self.wait)
        self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=u.hostname) if u.scheme == "wss" else raw
        key = base64.b64encode(secrets.token_bytes(16)).decode()
        self.sock.sendall((f"GET {u.path or '/'} HTTP/1.1\r\nHost: {u.hostname}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                           f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\nUser-Agent: pubkey-health-tracker\r\n\r\n").encode())
        while b"\r\n\r\n" not in self.buffer:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("closed during the handshake")
            self.buffer += chunk
        head, self.buffer = self.buffer.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise ConnectionError(head.split(b"\r\n", 1)[0].decode(errors="replace"))
        return self

    def __exit__(self, *_):
        try:
            self._frame(0x8, b"")
        except OSError:
            pass
        self.sock.close()

    def _frame(self, op, payload):
        mask = secrets.token_bytes(4)
        n = len(payload)
        head = bytes([0x80 | op]) + (bytes([0x80 | n]) if n < 126 else bytes([0x80 | 126]) + struct.pack(">H", n) if n < 65536
                                     else bytes([0x80 | 127]) + struct.pack(">Q", n))
        self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def _need(self, n):
        while len(self.buffer) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("closed")
            self.buffer += chunk

    def receive(self):
        """The next text message (str), answering pings on the way; None when the relay closes."""
        message = b""
        while True:
            self._need(2)
            op, n = self.buffer[0] & 0x0F, self.buffer[1] & 0x7F
            at = 2
            if n == 126:
                self._need(4)
                n, at = struct.unpack(">H", self.buffer[2:4])[0], 4
            elif n == 127:
                self._need(10)
                n, at = struct.unpack(">Q", self.buffer[2:10])[0], 10
            self._need(at + n)
            payload, fin, self.buffer = self.buffer[at:at + n], self.buffer[0] & 0x80, self.buffer[at + n:]
            if op == 0x8:
                return None
            if op == 0x9:
                self._frame(0xA, payload)
                continue
            if op in (0x0, 0x1, 0x2):
                message += payload
                if fin:
                    return message.decode(errors="replace")

    def publish(self, events):
        """Send the events and wait for the relay's OK to each: {event id: (accepted, message)} for those it answered in time."""
        for at, e in enumerate(events):        # ten a second: a relay that limits bursts takes them all
            if at and at % 10 == 0:
                time.sleep(1)
            self._frame(0x1, json.dumps(["EVENT", e], separators=(",", ":")).encode())
        wanted, said = {e["id"] for e in events}, {}
        end = time.time() + self.wait + len(events) / 10
        while wanted - said.keys() and time.time() < end:
            self.sock.settimeout(max(0.1, end - time.time()))
            try:
                text = self.receive()
            except (socket.timeout, TimeoutError):
                break
            if text is None:
                break
            try:
                msg = json.loads(text)
            except ValueError:
                continue
            if msg and msg[0] == "OK" and len(msg) >= 3 and msg[1] in wanted:
                said[msg[1]] = (bool(msg[2]), msg[3] if len(msg) > 3 else "")
        return said


class Publisher:
    """Events out to the relays, from a thread of its own, so that the tracker is never held up by a relay."""

    def __init__(self, secret, relays=RELAYS):
        self.secret, self.relays, self.inbox = secret, list(relays), queue.Queue()
        self.pubkey = xonly(secret)
        threading.Thread(target=self.work, daemon=True, name="nostr").start()

    def spend(self, txid, vout, spend_txid, height):
        self.inbox.put(("spend", (txid, vout, spend_txid, height)))

    def heartbeat(self, tip, watched):
        self.inbox.put(("beat", (tip, watched)))

    def work(self):
        while True:
            items = [self.inbox.get()]
            time.sleep(0.5)                     # what comes at once goes out together
            while True:
                try:
                    items.append(self.inbox.get_nowait())
                except queue.Empty:
                    break
            events, beat = [], None
            for kind, args in items:
                if kind == "spend":
                    events.append(spend_event(self.secret, *args))
                else:
                    beat = args                 # only the latest heartbeat matters
            if beat:
                events.append(heartbeat_event(self.secret, *beat))
            self.send(events)

    def send(self, events):
        results = {}

        def one(url):
            try:
                with Relay(url) as relay:
                    said = relay.publish(events)
                results[url] = sum(1 for ok, _ in said.values() if ok)
            except Exception as error:          # a relay down or refusing: the others have it
                results[url] = f"failed: {str(error)[:80]}"

        threads = [threading.Thread(target=one, args=(url,), daemon=True) for url in self.relays]
        for t in threads:
            t.start()
        for t in threads:
            t.join(WAIT * 3 + len(events) / 5)
        spends = sum(1 for e in events if ["t", SPEND_TAG] in e["tags"])
        what = (f"{spends} spend event{'s' if spends != 1 else ''}" if spends else "") + (" and " if spends and len(events) > spends else "") \
            + ("a heartbeat" if len(events) > spends else "")
        took = sum(1 for v in results.values() if isinstance(v, int) and v)
        (log.info if spends or not took else log.debug)("sent %s: taken by %d of %d relays %s", what, took, len(self.relays),
                                                        {u.split("//")[1]: v for u, v in results.items()})
