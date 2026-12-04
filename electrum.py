"""A small client for one Electrum server: JSON lines over TLS, a request or a batch at a time.

Electrum servers sign their own certificates, so there is no authority to
check a server's certificate against: it is taken on first use and pinned by
its hash from then on, which catches a different server on the same name
later and nothing more. Answers are the server's. server.version is sent once,
on opening: ElectrumX and Fulcrum refuse a second one on the same line.
Feed is a line kept open for what the server pushes.
"""
import hashlib
import http.client
import json
import logging
import queue
import socket
import ssl
import threading
import time

log = logging.getLogger("electrum")


class ElectrumError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


class Electrum:
    def __init__(self, host, port=50002, fingerprint=None, name="sleeping-coins/0.3", tls=True, timeout=60):
        self.host, self.port = host, port
        self.tls = tls              # off only for a stand-in server on the loopback, in the tests
        self.timeout = timeout      # seconds to connect, and to wait for an answer
        self.pinned = fingerprint   # sha256 of the server's certificate, once seen
        self.name = name
        self.sock = self.file = None
        self.next_id = 0
        self.version = None       # what the server said it is, once connected

    def connect(self):
        raw = socket.create_connection((self.host, self.port), timeout=self.timeout)
        if not self.tls:
            self.sock, self.fingerprint = raw, None
        else:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
            self.sock = context.wrap_socket(raw, server_hostname=self.host)
            self.fingerprint = hashlib.sha256(self.sock.getpeercert(binary_form=True)).hexdigest()
            if self.pinned and self.fingerprint != self.pinned:
                self.close()
                raise OSError(f"{self.host} presented a different certificate than before")
            self.pinned = self.fingerprint
        self.file = self.sock.makefile("rwb")
        # said once: ElectrumX and Fulcrum refuse a second server.version on the same line
        self.version = self.call([("server.version", (self.name, "1.4"))])[0]  # says who is asking, and checks the line

    def close(self):
        for closer in (self.file, self.sock):
            if closer is not None:
                try:
                    closer.close()
                except OSError:
                    pass
        self.sock = self.file = None

    def call(self, calls):
        """The results of [(method, params), ...], in order: one line to the server and back.

        A line found dead is opened again and the request sent once more (every
        request here only reads). ConnectionError when it drops again, or when
        the server will not answer at all; ElectrumError when it refuses a
        request, a batch too large for it included. A request the server
        refuses on its own (one script's history running longer than it will
        tell) comes back as an ElectrumError in that request's place.
        """
        requests = [{"jsonrpc": "2.0", "id": self.next_id + i, "method": method, "params": list(params)}
                    for i, (method, params) in enumerate(calls)]
        self.next_id += len(requests)
        for attempt in (1, 0):
            try:
                if self.file is None:
                    self.connect()
                return self.exchange(requests)
            except ConnectionError:
                self.close()
                if not attempt:
                    raise

    def exchange(self, requests):
        ids = [request["id"] for request in requests]
        try:
            self.file.write(json.dumps(requests if len(requests) > 1 else requests[0]).encode() + b"\n")
            self.file.flush()
            replies = {}
            while not set(ids) <= replies.keys():
                line = self.file.readline()
                if not line:
                    raise ConnectionError(f"{self.host} closed the connection")
                if not line.strip():
                    continue    # a keep-alive line
                for reply in (lambda parsed: parsed if isinstance(parsed, list) else [parsed])(json.loads(line)):
                    if reply.get("error") and reply.get("id") is None:
                        raise ElectrumError(reply["error"].get("code"), reply["error"].get("message"))
                    if reply.get("id") is not None:
                        replies[reply["id"]] = reply
        except (OSError, ValueError) as e:
            raise ConnectionError(f"{self.host}: {e}") from e
        return [reply["result"] if not reply.get("error") else
                ElectrumError(reply["error"].get("code"), reply["error"].get("message")) for reply in (replies[i] for i in ids)]

    def one(self, method, *params):
        return self.call([(method, params)])[0]


class Feed(Electrum):
    """A line kept open for what the server pushes.

    A thread of its own reads it: an answer goes to whoever asked for it
    (call), and what the server says on its own — a script it was asked to
    watch has changed, a new block header, a refusal that names no request
    — goes into `notices`, the queue every line shares, tagged with the
    server's name. A line found lost is closed and stays so until opened
    again: a new line has to be told again what to watch, which is the
    tracker's to do.

    A certificate other than the one pinned is taken again on trust, as on
    first use, and said in the log: certificates are renewed, and a tracker
    that stopped over it would watch nothing.
    """

    def __init__(self, host, port=50002, fingerprint=None, notices=None, **kwargs):
        super().__init__(host, port, fingerprint=fingerprint, **kwargs)
        self.server = f"{host}:{port}"
        self.notices = notices if notices is not None else queue.Queue()
        self.writing, self.arrived = threading.Lock(), threading.Condition()
        self.waiting, self.down, self.reader, self.buffer = {}, None, None, b""
        self.outgoing = None
        self.opened = False         # from the end of open() until the line is lost: only then may another thread write to it

    def open(self, deadline=60):
        """Open the line under a deadline of our own, and start reading it.

        The socket's timeout has been seen to sit far past itself in a TLS
        handshake on a lossy link (nine minutes once, against twenty
        seconds), so the opening runs in a thread of its own and is given
        up when the deadline passes. ConnectionError or OSError when no
        line is to be had.
        """
        self.down, self.reader, self.opened = None, None, False
        done, gave_up, outcome = threading.Event(), threading.Event(), {}

        def work():
            try:
                self.connect()
                if gave_up.is_set():            # opened too late: nobody is waiting for this line
                    self.close()
            except BaseException as e:          # reported in the caller
                outcome["error"] = e
            finally:
                done.set()

        threading.Thread(target=work, daemon=True, name=f"open {self.server}").start()
        if not done.wait(deadline):
            gave_up.set()
            self.drop(f"no line within {deadline} s")
            raise ConnectionError(self.down)
        if "error" in outcome:
            self.close()
            raise outcome["error"]
        self.reader = threading.Thread(target=self.read, daemon=True, name=f"read {self.server}")
        self.reader.start()
        self.opened = True

    def connect(self):
        raw = socket.create_connection((self.host, self.port), timeout=self.timeout)
        if not self.tls:
            self.sock, self.fingerprint = raw, None
        else:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
            self.sock = context.wrap_socket(raw, server_hostname=self.host)
            self.fingerprint = hashlib.sha256(self.sock.getpeercert(binary_form=True)).hexdigest()
            if self.pinned and self.fingerprint != self.pinned:
                log.warning("%s presents a certificate other than the one pinned (%s, now %s): taken again on trust, as on first use",
                            self.server, self.pinned[:16], self.fingerprint[:16])
            self.pinned = self.fingerprint
        self.buffer, self.outgoing = b"", self.sock.makefile("wb")
        # said once: ElectrumX and Fulcrum refuse a second server.version on the same line
        self.version = self.call([("server.version", (self.name, "1.4"))])[0]

    def close(self):
        super().close()
        for closer in (self.outgoing,):
            if closer is not None:
                try:
                    closer.close()
                except OSError:
                    pass
        self.outgoing = None

    def call(self, calls, timeout=None):
        """The results of [(method, params), ...], in order.

        ConnectionError when the line is lost or stays silent past
        `timeout` (its own by default), ElectrumError where the server
        refused a request. While the line is being opened, the caller reads
        it itself; after that the reader's thread does.
        """
        limit = timeout or self.timeout
        requests = [{"jsonrpc": "2.0", "id": self.next_id + i, "method": method, "params": list(params)}
                    for i, (method, params) in enumerate(calls)]
        with self.arrived:
            self.next_id += len(requests)
            for request in requests:
                self.waiting[request["id"]] = None
        try:
            with self.writing:
                if self.outgoing is None:
                    raise ConnectionError(f"{self.server}: the line is not open")
                self.outgoing.write(json.dumps(requests if len(requests) > 1 else requests[0]).encode() + b"\n")
                self.outgoing.flush()
            with self.arrived:
                until = time.monotonic() + limit
                while any(self.waiting[r["id"]] is None for r in requests):
                    if self.down:
                        raise ConnectionError(self.down)
                    left = until - time.monotonic()
                    if left <= 0:
                        self.drop(f"no answer within {limit:g} s")
                        raise ConnectionError(self.down)
                    if self.reader:
                        self.arrived.wait(left)
                    else:
                        break                       # being opened: nothing reads the line but this thread
                while not self.reader and any(self.waiting[r["id"]] is None for r in requests):
                    line = self.read_line()
                    if not line:
                        self.drop("it closed the connection")
                        raise ConnectionError(self.down)
                    if line.strip():
                        self.take(json.loads(line))
        except (OSError, ValueError) as e:
            self.drop(str(e) if isinstance(e, ConnectionError) else f"{type(e).__name__}: {e}")
            raise ConnectionError(self.down) from e
        finally:
            with self.arrived:
                replies = [self.waiting.pop(r["id"]) for r in requests]
        return [reply["result"] if not reply.get("error") else
                ElectrumError(reply["error"].get("code"), reply["error"].get("message")) for reply in replies]

    def take(self, message):
        """One line's worth of reply: the answers to those waiting for them, the rest to `notices`."""
        for reply in message if isinstance(message, list) else [message]:
            if not isinstance(reply, dict):
                raise ValueError(f"not a reply: {reply!r}"[:120])
            if reply.get("id") is not None and "method" not in reply:
                with self.arrived:
                    if reply["id"] in self.waiting:
                        self.waiting[reply["id"]] = reply
                        self.arrived.notify_all()
            else:
                self.notices.put((self.server, reply))

    def read_line(self):
        """One line off the socket, the socket's own timeout applying; empty when the server closed the line.

        The bytes are read straight from the socket rather than through a
        file made of it: a read that runs out of time leaves such a file
        unusable (a line that only waits would be taken for lost), while a
        socket waits on.
        """
        while b"\n" not in self.buffer:
            sock = self.sock
            if sock is None:                   # closed from this side meanwhile: the reader's thread ends on this
                return b""
            data = sock.recv(65536)
            if not data:
                return b""
            self.buffer += data
        line, self.buffer = self.buffer.split(b"\n", 1)
        return line

    def read(self):
        """The reader's thread: everything that comes in is handed to `take`, until the line is lost.

        A quiet line is not a lost one: the socket's timeout passing with
        nothing to read only means nothing was pushed.
        """
        try:
            while True:
                try:
                    line = self.read_line()
                except TimeoutError:
                    continue
                if not line:
                    raise ConnectionError(f"{self.server} closed the connection")
                if line.strip():
                    self.take(json.loads(line))
        except (OSError, ValueError) as e:
            self.drop(str(e) if isinstance(e, ConnectionError) else f"{type(e).__name__}: {e}")

    def drop(self, why):
        """The line is lost: it is closed, whoever waits on it is told, and it stays lost until opened again.

        The first reason stands: the reader's thread, finding the socket closed, says so too.
        """
        if self.down is None:
            self.down = ConnectionError(f"{self.server}: {why}")
        self.opened = False
        self.close()
        with self.arrived:
            self.arrived.notify_all()
