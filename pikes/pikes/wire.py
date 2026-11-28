"""The Pikes wire: frames, pipes, and encrypted links.

A *pipe* carries whole frames in order: a TCP socket (SocketPipe) or a
channel through a Pikes Room (RelayPipe, in node.py). A *Link* runs the
handshake over any pipe and encrypts everything after it, so a Room relaying
a pipe sees only ciphertext.

Handshake (each side sends one HELLO, plaintext JSON):
    {"pikes": 1, "role": "node"|"room", "pub": <ed25519>, "eph": <x25519>,
     "sig": sign("pikes-hs-1" + eph), "name": ..., ...extra}
Both sides check the signature, then take shared = X25519(my eph, their eph)
and derive one key per direction. Frames after that are
XSalsa20-Poly1305 with a counter nonce; a frame out of order kills the link.

Plain frame types inside a link (first byte):
    0x01 JSON object      0x02 voice (call id 8 | seq 4 | audio, already sealed)
"""
import hashlib
import json
import socket
import struct
import threading

import nacl.public
import nacl.secret
import nacl.exceptions

from .ids import Identity, b64, unb64, verify, pike_id

MAX_FRAME = 1 << 20
HS_TAG = b'pikes-hs-1'
T_JSON, T_VOICE = 1, 2


class PipeClosed(Exception):
    pass


def _recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise PipeClosed()
        buf += chunk
    return bytes(buf)


class SocketPipe:
    """Length-prefixed frames on a TCP socket. Call start() once on_data is set."""
    kind = 'direct'

    def __init__(self, sock, addr=None):
        self.sock = sock
        self.addr = addr or _peer(sock)
        self.on_data = None
        self.on_close = None
        self.lock = threading.Lock()
        self.closed = False
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        except OSError:
            pass

    def start(self):
        self.sock.settimeout(None)
        threading.Thread(target=self._reader, daemon=True, name='pikes-pipe').start()

    def _reader(self):
        try:
            while True:
                (n,) = struct.unpack('>I', _recv_exact(self.sock, 4))
                if n > MAX_FRAME:
                    raise PipeClosed()
                data = _recv_exact(self.sock, n)
                if self.on_data:
                    self.on_data(data)
        except (OSError, PipeClosed, struct.error):
            pass
        except Exception:
            import traceback
            traceback.print_exc()
        self.close()

    def send(self, data):
        if self.closed:
            raise PipeClosed()
        try:
            with self.lock:
                self.sock.sendall(struct.pack('>I', len(data)) + data)
        except OSError:
            self.close()
            raise PipeClosed()

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass
        if self.on_close:
            self.on_close()


def _peer(sock):
    try:
        return sock.getpeername()[:2]
    except OSError:
        return None


def dial(host, port, timeout=4.0):
    sock = socket.create_connection((host, int(port)), timeout=timeout)
    return SocketPipe(sock, (host, int(port)))


class Link:
    """An authenticated, encrypted session over a pipe.

    Callbacks (all called from the pipe's thread):
        on_ready(link)       handshake done; link.peer_id / link.hello are set
        on_json(link, obj)
        on_voice(link, bytes)
        on_close(link)
    """

    def __init__(self, ident, pipe, hello_extra=None, initiator=False, expect_id=None):
        self.ident = ident
        self.pipe = pipe
        self.initiator = initiator
        self.expect_id = expect_id
        self.eph = nacl.public.PrivateKey.generate()
        self.hello = None
        self.peer_pub = None
        self.peer_id = None
        self.ready = False
        self.closed = False
        self.error = ''
        self.tx = self.rx = None
        self.tx_n = self.rx_n = 0
        self.tx_lock = threading.Lock()
        self.ready_ev = threading.Event()
        self.on_ready = self.on_json = self.on_voice = self.on_close = None
        self.data = {}            # for whoever owns the link
        self._extra = hello_extra or {}
        pipe.on_data = self._on_data
        pipe.on_close = self._on_pipe_close

    @property
    def kind(self):
        return self.pipe.kind

    def start(self):
        eph = bytes(self.eph.public_key)
        hello = dict(self._extra)
        hello.update({'pikes': 1, 'pub': b64(self.ident.pub), 'eph': b64(eph),
                      'sig': b64(self.ident.sign(HS_TAG + eph))})
        try:
            self.pipe.send(json.dumps(hello).encode())
        except PipeClosed:
            self.close('could not send hello')
            return
        if hasattr(self.pipe, 'start'):
            self.pipe.start()

    def wait_ready(self, timeout=6.0):
        self.ready_ev.wait(timeout)
        return self.ready and not self.closed

    # -- incoming -------------------------------------------------------------------
    def _on_data(self, data):
        if self.closed:
            return
        if self.hello is None:
            self._handshake(data)
            return
        nonce, ct = data[:24], data[24:]
        if nonce != self._nonce(self.rx_n):
            self.close('frame out of order')
            return
        try:
            pt = self.rx.decrypt(ct, nonce)
        except nacl.exceptions.CryptoError:
            self.close('bad frame')
            return
        self.rx_n += 1
        if not pt:
            return
        t, body = pt[0], pt[1:]
        try:
            if t == T_JSON:
                obj = json.loads(body)
                if isinstance(obj, dict) and self.on_json:
                    self.on_json(self, obj)
            elif t == T_VOICE and self.on_voice:
                self.on_voice(self, body)
        except ValueError:
            pass

    def _handshake(self, data):
        try:
            h = json.loads(data)
            pub, eph, sig = unb64(h['pub']), unb64(h['eph']), unb64(h['sig'])
            if h.get('pikes') != 1 or len(pub) != 32 or len(eph) != 32:
                raise ValueError('not a Pikes hello')
            if not verify(pub, HS_TAG + eph, sig):
                raise ValueError('hello signature is wrong')
        except (ValueError, KeyError, TypeError) as e:
            self.close('handshake: %s' % e)
            return
        pid = pike_id(pub)
        if self.expect_id and pid != self.expect_id:
            self.close('that address belongs to %s, not %s' % (pid, self.expect_id))
            return
        if pid == self.ident.id:
            self.close('that is me')
            return
        shared = nacl.public.Box(self.eph, nacl.public.PublicKey(eph)).shared_key()
        mine = bytes(self.eph.public_key)
        k_lo = hashlib.blake2b(shared + b'lo', digest_size=32).digest()
        k_hi = hashlib.blake2b(shared + b'hi', digest_size=32).digest()
        tx, rx = (k_lo, k_hi) if mine < eph else (k_hi, k_lo)
        self.tx, self.rx = nacl.secret.SecretBox(tx), nacl.secret.SecretBox(rx)
        self.hello, self.peer_pub, self.peer_id = h, pub, pid
        self.ready = True
        self.ready_ev.set()
        if self.on_ready:
            self.on_ready(self)

    def _on_pipe_close(self):
        self.close(self.error or 'closed')

    # -- outgoing -------------------------------------------------------------------
    @staticmethod
    def _nonce(n):
        return n.to_bytes(24, 'big')

    def _send(self, plain):
        if not self.ready or self.closed:
            raise PipeClosed()
        with self.tx_lock:
            nonce = self._nonce(self.tx_n)
            self.tx_n += 1
            ct = self.tx.encrypt(plain, nonce).ciphertext
            self.pipe.send(nonce + ct)

    def send(self, obj):
        """Send a JSON object. Returns False if the link is gone."""
        try:
            self._send(bytes([T_JSON]) + json.dumps(obj, separators=(',', ':')).encode())
            return True
        except PipeClosed:
            return False

    def send_voice(self, data):
        try:
            self._send(bytes([T_VOICE]) + data)
            return True
        except PipeClosed:
            return False

    def close(self, why=''):
        if self.closed:
            return
        self.closed = True
        self.error = self.error or why
        self.ready_ev.set()
        try:
            self.pipe.close()
        except Exception:
            pass
        if self.on_close:
            self.on_close(self)
