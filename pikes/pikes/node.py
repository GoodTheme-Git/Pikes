"""The Pikes node: the program everyone runs. No server needed.

    node = Node('~/.pikes')
    node.listen(lambda kind, ev: print(kind, ev))
    node.start()
    node.add_buddy('ABCD-EFGH-IJKL-MNOP')
    node.send_text('ABCD-EFGH-IJKL-MNOP', 'hey')
    node.call('ABCD-EFGH-IJKL-MNOP')

How a node reaches someone, best first:
    1. an address it already knows (typed in, last that worked, LAN beacon, tailnet)
    2. addresses a Pikes Room has for them, dialled directly
    3. a channel relayed through the Room (still end-to-end encrypted)
If none work, a text goes to the Rooms as sealed mail, or waits in the outbox.

Events passed to listeners: (kind, dict)
    presence {id}         buddies {}            nearby {}
    msg {id, entry}       msg-state {id, mid, state}
    typing {id}           nudge {id}
    call {cid, id, state, ...}                  room {addr}
    update {state: installing/ready/failed, version, notes, error}
    chan {room, ch, m}    log {text}
"""
import collections
import json
import os
import socket
import threading
import time
import traceback
import weakref

import nacl.secret
import nacl.exceptions

from . import NODE_PORT, __version__
from . import audio, discovery, update
from .groups import GroupsMixin, is_group
from .ids import Identity, b64, unb64, norm_id, pike_id, seal_mail, open_mail
from .wire import Link, PipeClosed, SocketPipe, dial

STATUSES = ('online', 'away', 'busy', 'invisible')
RING_TIMEOUT = 45
MAX_TEXT = 4000


def _now():
    return time.time()


def _rid(n=6):
    return os.urandom(n).hex()


def _load_json(path, default):
    try:
        with open(path, encoding='utf-8') as f:
            v = json.load(f)
        return v if isinstance(v, type(default)) else default
    except (OSError, ValueError):
        return default


def _save_json(path, obj):
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(obj, f, indent=1)
    os.replace(tmp, path)


def parse_addr(s, default_port=NODE_PORT):
    """'host', 'host:port', '[v6]:port' -> (host, port) or None."""
    s = (s or '').strip()
    for pre in ('pikes://', 'pikesroom://', 'room://'):
        if s.lower().startswith(pre):
            s = s[len(pre):]
    s = s.split('/')[0].split('#')[0]
    if not s:
        return None
    if s.startswith('['):
        host, _, rest = s[1:].partition(']')
        port = rest.lstrip(':') or default_port
    elif s.count(':') == 1:
        host, port = s.split(':')
    else:
        host, port = s, default_port
    try:
        port = int(port)
    except ValueError:
        return None
    if not host or not 0 < port < 65536:
        return None
    return host, port


# =============================================================================
# rooms
# =============================================================================
class RelayPipe:
    """A pipe whose frames travel through a Pikes Room."""
    kind = 'room'

    def __init__(self, room, peer, ch):
        self.room, self.peer, self.ch = room, peer, ch
        self.on_data = self.on_close = None
        self.closed = False
        self.addr = None

    def send(self, data):
        if self.closed or not self.room.send({'t': 'relay', 'to': self.peer, 'ch': self.ch, 'd': b64(data)}):
            raise PipeClosed()

    def feed(self, data):
        if not self.closed and self.on_data:
            self.on_data(data)

    def close(self, tell=True):
        if self.closed:
            return
        self.closed = True
        if tell:
            self.room.send({'t': 'relay', 'to': self.peer, 'ch': self.ch, 'end': 1})
        self.room.pipes.pop((self.peer, self.ch), None)
        if self.on_close:
            self.on_close()


class RoomConn:
    """This node's connection to one Pikes Room. Reconnects by itself."""

    def __init__(self, node, addr, password='', room_id=None):
        self.node = node
        self.addr = addr
        self.password = password
        self.room_id = norm_id(room_id) if room_id else None
        self.state = 'connecting'
        self.error = ''
        self.info = {}
        self.link = None
        self.enabled = True
        self.pipes = {}
        self.pending = {}                 # lookup query -> [Event, result]
        self.chans = {}                   # channel -> deque of messages
        self.joined = set()
        self.who_list = []
        self._wake = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True, name='pikes-room')

    def start(self):
        self.thread.start()

    def stop(self):
        self.enabled = False
        self._wake.set()
        if self.link:
            self.link.close('leaving')

    @property
    def online(self):
        return self.state == 'online' and self.link is not None and not self.link.closed

    def send(self, obj):
        l = self.link
        return bool(l and l.ready and not l.closed and l.send(obj))

    def _set(self, state, error=''):
        self.state, self.error = state, error
        self.node.emit('room', addr=self.addr)

    def _run(self):
        backoff = 3
        while self.enabled:
            hp = parse_addr(self.addr, default_port=14116)
            if not hp:
                self._set('error', 'not an address')
                return
            self._set('connecting', self.error)
            try:
                pipe = dial(*hp, timeout=5)
                link = Link(self.node.ident, pipe, self.node.hello_extra(), initiator=True, expect_id=self.room_id)
                link.on_json = self._on_json
                link.on_close = lambda l: self._wake.set()
                self.link = link
                link.start()
                if not link.wait_ready(8):
                    raise OSError(link.error or 'no answer')
                if link.hello.get('role') != 'room':
                    link.close('not a room')
                    raise OSError('that is a Pikes node, not a Room')
                self.room_id = link.peer_id
                self.info = {'name': link.hello.get('name') or self.addr}
                self.send(self.node.reg_msg(self.password))
                backoff = 3
                while self.enabled and not link.closed:
                    self._wake.wait(30)
                    self._wake.clear()
                    if not link.closed:
                        self.send({'t': 'ping'})
                if self.state == 'refused':
                    return
                self._set('connecting', link.error)
            except OSError as e:
                self._set('error', str(e) or type(e).__name__)
            for p in list(self.pipes.values()):
                p.close(tell=False)
            if not self.enabled:
                break
            self._wake.wait(backoff)
            self._wake.clear()
            backoff = min(60, backoff * 2)
        self._set('off')

    def _on_json(self, link, m):
        t = m.get('t')
        try:
            if t == 'reg-ok':
                self.info.update({k: m.get(k) for k in ('name', 'motd', 'users', 'you', 'channels')})
                self._set('online')
                self.send({'t': 'watch', 'ids': list(self.node.buddies)})
                self.node.updater.on_room(self, m.get('upd'))
                for ch in self.joined:
                    self.send({'t': 'join', 'ch': ch})
            elif t == 'reg-no':
                self.enabled = False
                self.state, self.error = 'refused', m.get('why') or 'refused'
                self.node.emit('room', addr=self.addr)
                link.close('refused')
            elif t == 'look-r':
                p = self.pending.get(m.get('q'))
                if p:
                    p[1] = m
                    p[0].set()
            elif t == 'relay':
                self.node._relay_in(self, m)
            elif t == 'mail':
                self.node._mail_in(self, m)
            elif t == 'pres':
                self.node._room_presence(self, m)
            elif t == 'chan':
                ch = str(m.get('ch', ''))
                self.chans.setdefault(ch, collections.deque(maxlen=300)).append(m)
                self.node.emit('chan', room=self.addr, ch=ch, m=m)
            elif t == 'who-r':
                self.who_list = m.get('users') or []
                self.node.emit('room', addr=self.addr)
            elif t == 'chans-r':
                self.info['channels'] = m.get('channels') or []
                self.node.emit('room', addr=self.addr)
            elif t and t.startswith('upd'):
                self.node.updater.on_msg(self, m)
            elif t == 'notice':
                self.node.emit('log', text='%s: %s' % (self.info.get('name', self.addr), m.get('text', '')))
        except Exception:
            traceback.print_exc()

    def lookup(self, pid, timeout=4.0):
        if not self.online:
            return None
        ev = threading.Event()
        self.pending[pid] = [ev, None]
        self.send({'t': 'look', 'q': pid})
        ev.wait(timeout)
        return self.pending.pop(pid, [None, None])[1]

    def relay_link(self, pid):
        ch = _rid(4)
        pipe = RelayPipe(self, pid, ch)
        self.pipes[(pid, ch)] = pipe
        return pipe

    def join(self, ch):
        self.joined.add(ch)
        self.chans.setdefault(ch, collections.deque(maxlen=300))
        self.send({'t': 'join', 'ch': ch})

    def part(self, ch):
        self.joined.discard(ch)
        self.send({'t': 'part', 'ch': ch})

    def say(self, ch, text):
        return self.send({'t': 'say', 'ch': ch, 'text': text})


# =============================================================================
# calls
# =============================================================================
class Call:
    def __init__(self, node, cid, pid, outgoing, key):
        self.node, self.cid, self.pid, self.outgoing = node, cid, pid, outgoing
        self.key = key
        self.box = nacl.secret.SecretBox(key)
        self.dir = 0 if outgoing else 1
        self.state = 'calling' if outgoing else 'ringing'
        self.reason = ''
        self.t0 = _now()
        self.started = None
        self.seq = 0
        self.rx = 0
        self.udp_rx = 0
        self.udp_peer = None
        self.use_udp = False
        self.asked_tcp = False
        self.audio = None
        self.link = None
        self.gc = None                # the GroupCall this is a leg of

    @property
    def duration(self):
        return (_now() - self.started) if self.started else 0

    @property
    def path(self):
        if not self.link:
            return ''
        if self.use_udp:
            return 'direct (UDP)'
        return 'through a Room' if self.link.kind == 'room' else 'direct (TCP)'

    def _nonce(self, d, seq):
        return bytes([d]) + seq.to_bytes(8, 'big') + bytes(15)

    def send_frame(self, enc):
        self.seq += 1
        ct = self.box.encrypt(enc, self._nonce(self.dir, self.seq)).ciphertext
        pkt = bytes.fromhex(self.cid) + self.seq.to_bytes(4, 'big') + ct
        if self.use_udp and self.udp_peer and self.node.udp:
            try:
                self.node.udp.sendto(b'PK' + pkt, self.udp_peer)
                return
            except OSError:
                self.use_udp = False
        if self.link:
            self.link.send_voice(pkt)

    def recv_frame(self, seq, ct, udp=False):
        try:
            enc = self.box.decrypt(ct, self._nonce(1 - self.dir, seq))
        except nacl.exceptions.CryptoError:
            return
        self.rx += 1
        if udp:
            self.udp_rx += 1
        if self.audio:
            self.audio.play(seq, enc, self.cid if self.gc else '')

    def info(self):
        a = self.audio
        return {'cid': self.cid, 'id': self.pid, 'state': self.state, 'outgoing': self.outgoing,
                'reason': self.reason, 'duration': self.duration, 'path': self.path,
                'muted': bool(a and a.muted), 'mic': a.mic_level if a else 0, 'spk': a.spk_level if a else 0,
                'error': a.error if a else '', 'lost': a.jitter.lost if a else 0}


# =============================================================================
# the node
# =============================================================================
class Node(GroupsMixin):
    def __init__(self, profile='~/.pikes', name=None, port=None, host='0.0.0.0', audio_backend=None):
        self.dir = os.path.abspath(os.path.expanduser(profile))
        os.makedirs(os.path.join(self.dir, 'history'), exist_ok=True)
        self.ident = Identity.load_or_create(os.path.join(self.dir, 'identity.json'))
        self.id = self.ident.id
        self.cfg_path = os.path.join(self.dir, 'config.json')
        self.cfg = {'name': '', 'status': 'online', 'msg': '', 'rooms': [], 'lan': True, 'tailscale': True,
                    'port': NODE_PORT, 'sounds': True, 'listed': False, 'auto_update': True,
                    'update_urls': []}
        self.cfg.update(_load_json(self.cfg_path, {}))
        if name:
            self.cfg['name'] = name
        if not self.cfg['name']:
            self.cfg['name'] = os.environ.get('USER') or os.environ.get('USERNAME') or 'Pikester'
        if port is not None:
            self.cfg['port'] = int(port)
        self.host = host
        self.audio_backend = audio_backend
        self.buddies = _load_json(os.path.join(self.dir, 'buddies.json'), {})
        self.outbox = _load_json(os.path.join(self.dir, 'outbox.json'), {})
        self.links = {}
        self.all_links = weakref.WeakSet()
        self.peers = {}               # what we know about anyone: name, status, msg, room_online
        self.nearby = {}              # id -> {name, addr, via, seen}
        self.rooms = {}
        self.calls = {}
        self.hist = {}
        self.seen = collections.OrderedDict()
        self.dialing = set()
        self.last_try = {}
        self.lock = threading.RLock()
        self.listeners = []
        self.port = None
        self.udp = None
        self.server = None
        self.lan = None
        self.ts = None
        self.running = False
        self.updater = update.Updater(self)
        self._groups_init()

    _load = staticmethod(lambda p, d: _load_json(p, d))
    _save = staticmethod(lambda p, o: _save_json(p, o))

    # -- events ----------------------------------------------------------------------
    def listen(self, fn):
        self.listeners.append(fn)

    def emit(self, kind, **ev):
        for fn in list(self.listeners):
            try:
                fn(kind, ev)
            except Exception:
                traceback.print_exc()

    def log(self, text):
        self.emit('log', text=text)

    # -- lifecycle -----------------------------------------------------------------------
    def start(self):
        self.running = True
        base = int(self.cfg.get('port') or NODE_PORT)
        for port in [base] + list(range(base + 10, base + 30)):
            s = u = None
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.bind((self.host, port))
                s.listen(32)
                port = s.getsockname()[1]
                u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                u.bind((self.host, port))
            except OSError:
                for x in (s, u):
                    if x:
                        x.close()
                continue
            self.server, self.udp, self.port = s, u, port
            break
        if not self.server:
            raise OSError('no free port for Pikes near %d' % base)
        threading.Thread(target=self._accept, daemon=True, name='pikes-accept').start()
        threading.Thread(target=self._udp_rx, daemon=True, name='pikes-udp').start()
        threading.Thread(target=self._maintain, daemon=True, name='pikes-maint').start()
        if self.cfg.get('lan', True):
            self.lan = discovery.LanBeacon(self._beacon, self._lan_peer)
            if not self.lan.start():
                self.log('LAN discovery is off: UDP %d is not available' % discovery.LAN_PORT)
        for r in self.cfg.get('rooms', []):
            if r.get('on', True):
                self._open_room(r)
        self.log('Pikes %s up as %s (%s) on port %d' % (__version__, self.cfg['name'], self.id, self.port))
        return self

    def stop(self):
        self.running = False
        for gc in list(self.gcalls.values()):
            self._gc_hangup(gc)
        for c in list(self.calls.values()):
            self.hangup(c.cid)
        for l in list(self.links.values()) + list(self.all_links):
            l.close('signing off')
        for r in list(self.rooms.values()):
            r.stop()
        if self.lan:
            self.lan.stop()
        for s in (self.server, self.udp):
            if s is None:
                continue
            try:
                s.shutdown(socket.SHUT_RDWR)      # wakes a thread blocked in accept()/recvfrom()
            except OSError:
                pass
            try:
                s.close()
            except Exception:
                pass

    def save_cfg(self):
        _save_json(self.cfg_path, self.cfg)

    def save_buddies(self):
        _save_json(os.path.join(self.dir, 'buddies.json'), self.buddies)

    def save_outbox(self):
        _save_json(os.path.join(self.dir, 'outbox.json'), self.outbox)

    # -- who am I ----------------------------------------------------------------------
    @property
    def name(self):
        return self.cfg['name']

    @property
    def shown_status(self):
        s = self.cfg.get('status', 'online')
        return 'offline' if s == 'invisible' else s

    def hello_extra(self):
        h = {'role': 'node', 'name': self.name, 'port': self.port, 'v': __version__}
        if self.updater.have:
            h['rel'] = self.updater.have['version']      # the release we can hand out
        return h

    def my_addrs(self):
        out = ['%s:%d' % (ip, self.port) for ip in discovery.local_ips()]
        if self.ts:
            out = ['%s:%d' % (ip, self.port) for ip in self.ts.get('self', [])] + out
        return out

    def pres_msg(self):
        return {'t': 'pres', 'status': self.shown_status, 'msg': self.cfg.get('msg', ''), 'name': self.name}

    def reg_msg(self, password=''):
        return {'t': 'reg', 'name': self.name, 'status': self.shown_status, 'msg': self.cfg.get('msg', ''),
                'addrs': [] if self.cfg.get('status') == 'invisible' else self.my_addrs(),
                'key': password, 'listed': bool(self.cfg.get('listed'))}

    def set_status(self, status=None, msg=None, name=None):
        if status in STATUSES:
            self.cfg['status'] = status
        if msg is not None:
            self.cfg['msg'] = str(msg)[:200]
        if name:
            self.cfg['name'] = str(name).strip()[:60]
        self.save_cfg()
        p = self.pres_msg()
        for l in list(self.links.values()):
            l.send(p)
        for r in self.rooms.values():
            r.send(dict(self.reg_msg(r.password), t='set'))
        self.emit('presence', id=self.id)

    # -- names, presence ----------------------------------------------------------------
    def display_name(self, pid):
        if is_group(pid):
            g = self.group(pid)
            return g['name'] if g else 'Group'
        b = self.buddies.get(pid) or {}
        return b.get('alias') or (self.peers.get(pid) or {}).get('name') or \
            (self.nearby.get(pid) or {}).get('name') or pid

    def presence(self, pid):
        """-> (status, message, via) where status is online/away/busy/offline."""
        if is_group(pid):
            return self.group_presence(pid)
        p = self.peers.get(pid) or {}
        l = self.links.get(pid)
        if l and not l.closed:
            return p.get('status', 'online'), p.get('msg', ''), l.kind
        if p.get('room_online'):
            return p.get('status', 'online'), p.get('msg', ''), 'room'
        n = self.nearby.get(pid)
        if n and _now() - n['seen'] < 20:
            return n.get('status', 'online'), '', n['via']
        return 'offline', p.get('msg', ''), ''

    # -- buddies ------------------------------------------------------------------------
    def add_buddy(self, who, alias='', group='Buddies'):
        """who: a Pike ID, or an address to knock on. Returns the ID (or raises ValueError)."""
        pid = norm_id(who)
        addr = None
        if not pid:
            hp = parse_addr(who)
            if not hp:
                raise ValueError('That is not a Pike ID or an address.')
            pid = self.connect_addr(*hp)
            if not pid:
                raise ValueError('Nobody running Pikes answered at %s:%d.' % hp)
            addr = '%s:%d' % hp
        if pid == self.id:
            raise ValueError('That is your own Pike ID.')
        with self.lock:
            b = self.buddies.setdefault(pid, {'added': _now()})
            if alias:
                b['alias'] = alias
            b['group'] = group or b.get('group') or 'Buddies'
            if addr:
                b.setdefault('addrs', [])
                if addr not in b['addrs']:
                    b['addrs'].append(addr)
            l = self.links.get(pid)
            if l:
                b['pub'] = b64(l.peer_pub)
                if l.kind == 'direct' and l.pipe.addr:
                    port = l.pipe.addr[1] if l.initiator else l.hello.get('port')
                    if port:
                        b['last_addr'] = '%s:%s' % (l.pipe.addr[0], port)
            self.save_buddies()
        for r in self.rooms.values():
            r.send({'t': 'watch', 'ids': list(self.buddies)})
        self.emit('buddies')
        self.connect(pid)
        return pid

    def remove_buddy(self, pid):
        with self.lock:
            self.buddies.pop(pid, None)
            self.save_buddies()
        self.emit('buddies')

    def set_buddy(self, pid, **kw):
        with self.lock:
            b = self.buddies.get(pid)
            if b is None:
                return
            for k, v in kw.items():
                if k == 'addrs':
                    b['addrs'] = [a for a in v if parse_addr(a)]
                elif v is None:
                    b.pop(k, None)
                else:
                    b[k] = v
            self.save_buddies()
        self.emit('buddies')

    # -- connections ----------------------------------------------------------------------
    def _accept(self):
        while self.running:
            try:
                sock, addr = self.server.accept()
            except OSError:
                if not self.running:
                    return
                time.sleep(0.5)
                continue
            if not self.running:
                sock.close()
                return
            self._wire(Link(self.ident, SocketPipe(sock, addr[:2]), self.hello_extra())).start()

    def _wire(self, link):
        self.all_links.add(link)
        link.on_ready = self._on_ready
        link.on_json = self._on_json
        link.on_voice = self._on_voice_link
        link.on_close = self._on_close
        return link

    def _rank(self, link):
        lo = min(self.id, link.peer_id)
        init = self.id if link.initiator else link.peer_id
        return (1 if link.kind == 'direct' else 0, 1 if init == lo else 0)

    def _on_ready(self, link):
        pid = link.peer_id
        h = link.hello
        if h.get('role') == 'room':
            link.close('rooms are joined in Rooms, not as buddies')
            return
        with self.lock:
            old = self.links.get(pid)
            if old is not None and not old.closed and old is not link:
                if self._rank(old) >= self._rank(link):
                    link.data['dup'] = True
                    link.close('duplicate')
                    return
                old.data['dup'] = True
                self.links[pid] = link
                for c in self.calls.values():
                    if c.link is old:
                        c.link = link
                old.close('replaced by a better connection')
            self.links[pid] = link
            p = self.peers.setdefault(pid, {})
            p['name'] = str(h.get('name') or '')[:60] or pid
            p['pub'] = b64(link.peer_pub)
            p.setdefault('status', 'online')
            b = self.buddies.get(pid)
            if b is not None:
                b['pub'] = b64(link.peer_pub)
                if link.kind == 'direct' and link.pipe.addr:
                    ip = link.pipe.addr[0]
                    port = link.pipe.addr[1] if link.initiator else h.get('port')
                    if port:
                        b['last_addr'] = '%s:%s' % (ip, port)
                self.save_buddies()
        link.send(self.pres_msg())
        self._flush(pid)
        self._gflush(pid)
        self.updater.on_peer(link)
        self.emit('presence', id=pid)

    def _on_close(self, link):
        pid = link.peer_id
        if not pid:
            return
        with self.lock:
            if self.links.get(pid) is link:
                del self.links[pid]
            else:
                return
        for c in list(self.calls.values()):
            if c.link is link and c.state != 'ended':
                self._end_call(c, 'connection lost')
        if self.running and pid in self.buddies:
            threading.Timer(2.0, self.connect, (pid,)).start()
        self.emit('presence', id=pid)

    def connect_addr(self, host, port, expect=None, timeout=4.0):
        """Dial an address; returns the Pike ID that answered (or None)."""
        try:
            link = self._wire(Link(self.ident, dial(host, port, timeout), self.hello_extra(),
                                   initiator=True, expect_id=expect))
        except OSError:
            return None
        link.start()
        if not link.wait_ready(timeout + 2):
            link.close('timeout')
            return None
        if link.hello.get('role') == 'room':
            return None
        return link.peer_id

    def connect(self, pid, wait=False):
        """Try every way of reaching pid, in the background (or wait for it)."""
        if pid in self.links or not self.running:
            return True
        if wait:
            return self._dial(pid)
        threading.Thread(target=self._dial, args=(pid,), daemon=True, name='pikes-dial').start()
        return False

    def _dial(self, pid):
        with self.lock:
            if pid in self.dialing:
                return False
            self.dialing.add(pid)
            self.last_try[pid] = _now()
        try:
            ok = self._dial_inner(pid)
        finally:
            self.dialing.discard(pid)
        if not ok:
            self._mail_outbox(pid)
            self._gmail_outbox(pid)
        return ok

    def _dial_inner(self, pid):
        tried = set()

        def attempt(addr):
            hp = parse_addr(addr)
            if not hp or hp in tried or pid in self.links:
                return pid in self.links
            tried.add(hp)
            return self.connect_addr(*hp, expect=pid, timeout=2.5) == pid

        b = self.buddies.get(pid) or {}
        cands = list(b.get('addrs') or [])
        if b.get('last_addr'):
            cands.insert(0, b['last_addr'])
        cands += list((self.peers.get(pid) or {}).get('addrs') or [])
        n = self.nearby.get(pid)
        if n:
            cands.insert(0, n['addr'])
        for a in cands:
            if attempt(a):
                return True
        for r in list(self.rooms.values()):
            if pid in self.links:
                return True
            res = r.lookup(pid)
            if not res or not res.get('online'):
                continue
            self._learn_pub(pid, res.get('pub'))
            for a in res.get('addrs') or []:
                if attempt(a):
                    return True
            link = self._wire(Link(self.ident, r.relay_link(pid), self.hello_extra(), initiator=True, expect_id=pid))
            link.start()
            if link.wait_ready(8):
                return True
            link.close('timeout')
        return pid in self.links

    def _learn_pub(self, pid, pub64):
        try:
            pub = unb64(pub64)
        except (ValueError, TypeError):
            return None
        if pike_id(pub) != pid:
            return None
        with self.lock:
            self.peers.setdefault(pid, {})['pub'] = pub64
            if pid in self.buddies and self.buddies[pid].get('pub') != pub64:
                self.buddies[pid]['pub'] = pub64
                self.save_buddies()
        return pub

    def pub_of(self, pid):
        for src in (self.buddies.get(pid) or {}, self.peers.get(pid) or {}):
            if src.get('pub'):
                try:
                    return unb64(src['pub'])
                except ValueError:
                    pass
        return None

    # -- rooms -------------------------------------------------------------------------
    def _open_room(self, r):
        addr = r['addr']
        if addr in self.rooms:
            return self.rooms[addr]
        rc = RoomConn(self, addr, r.get('password', ''), r.get('id'))
        self.rooms[addr] = rc
        rc.start()
        return rc

    def add_room(self, addr, password=''):
        hp = parse_addr(addr, 14116)
        if not hp:
            raise ValueError('That is not a Room address (host or host:port).')
        rid = addr.split('#')[1] if '#' in addr else None
        addr = '%s:%d' % hp
        with self.lock:
            rooms = [r for r in self.cfg['rooms'] if r['addr'] != addr]
            rec = {'addr': addr, 'password': password, 'on': True}
            if rid:
                rec['id'] = rid
            rooms.append(rec)
            self.cfg['rooms'] = rooms
            self.save_cfg()
        self.emit('room', addr=addr)
        return self._open_room(rec)

    def remove_room(self, addr):
        rc = self.rooms.pop(addr, None)
        if rc:
            rc.stop()
        self.cfg['rooms'] = [r for r in self.cfg['rooms'] if r['addr'] != addr]
        self.save_cfg()
        self.emit('room', addr=addr)

    def _relay_in(self, room, m):
        frm, ch = norm_id(m.get('from')), str(m.get('ch', ''))
        if not frm or not ch:
            return
        key = (frm, ch)
        pipe = room.pipes.get(key)
        if m.get('end'):
            if pipe:
                pipe.close(tell=False)
            return
        try:
            data = unb64(m.get('d', ''))
        except ValueError:
            return
        if pipe is None:
            pipe = RelayPipe(room, frm, ch)
            room.pipes[key] = pipe
            self._wire(Link(self.ident, pipe, self.hello_extra(), expect_id=frm)).start()
        pipe.feed(data)

    def _room_presence(self, room, m):
        pid = norm_id(m.get('id'))
        if not pid:
            return
        with self.lock:
            p = self.peers.setdefault(pid, {})
            was = p.get('room_online')
            p['room_online'] = bool(m.get('online'))
            for k in ('name', 'status', 'msg'):
                if m.get(k) is not None and pid not in self.links:
                    p[k] = str(m[k])[:200]
            if m.get('pub'):
                self._learn_pub(pid, m['pub'])
        if p['room_online'] and not was and pid in self.buddies:
            self.connect(pid)
        l = self.links.get(pid)
        if not p['room_online'] and l and isinstance(l.pipe, RelayPipe) and l.pipe.room is room:
            l.close('they left the Room')
        self.emit('presence', id=pid)

    def _mail_in(self, room, m):
        try:
            pub, obj = open_mail(self.ident, unb64(m.get('d', '')))
        except ValueError as e:
            self.log('Dropped a piece of mail: %s' % e)
            return
        pid = pike_id(pub)
        with self.lock:
            p = self.peers.setdefault(pid, {})
            p['pub'] = b64(pub)
            if obj.get('name') and not p.get('name'):
                p['name'] = str(obj['name'])[:60]
        if obj.get('t') == 'msg':
            self._got_msg(pid, obj, via='room mail')
        else:
            self._group_mail(pid, obj)

    # -- discovery ---------------------------------------------------------------------
    def _beacon(self):
        if self.cfg.get('status') == 'invisible' or not self.cfg.get('lan', True):
            return None
        return {'pikes': 1, 'id': self.id, 'name': self.name, 'port': self.port, 'status': self.shown_status}

    def _lan_peer(self, b, ip):
        pid = norm_id(b.get('id'))
        if not pid or pid == self.id:
            return
        try:
            port = int(b.get('port'))
        except (TypeError, ValueError):
            return
        new = pid not in self.nearby
        self.nearby[pid] = {'name': str(b.get('name', ''))[:60], 'addr': '%s:%d' % (ip, port), 'via': 'lan',
                            'seen': _now(), 'status': str(b.get('status', 'online'))}
        if new:
            self.emit('nearby')
            if pid in self.buddies:
                self.connect(pid)

    def _tailscale_scan(self):
        st = discovery.tailscale_status()
        self.ts = st
        if not st:
            return
        for p in st['peers']:
            if not p['online']:
                continue
            for ip in p['ips'][:1]:
                for port in (NODE_PORT, NODE_PORT + 10):
                    pid = self.connect_addr(ip, port, timeout=1.5)
                    if pid:
                        self.nearby[pid] = {'name': self.display_name(pid), 'addr': '%s:%d' % (ip, port),
                                            'via': 'tailnet', 'seen': _now() + 120, 'host': p['name']}
        self.emit('nearby')

    def _maintain(self):
        n = 0
        while self.running:
            time.sleep(5)
            n += 1
            try:
                for pid in list(self.buddies):
                    if pid in self.links or pid in self.dialing:
                        continue
                    hint = pid in self.nearby or (self.peers.get(pid) or {}).get('room_online') or \
                        (pid in self.outbox and self.outbox[pid])
                    gap = 20 if hint else 90
                    if _now() - self.last_try.get(pid, 0) > gap:
                        self.connect(pid)
                for pid in list(self.goutbox):
                    if pid not in self.buddies and pid not in self.links and pid not in self.dialing \
                            and _now() - self.last_try.get(pid, 0) > 30:
                        self.connect(pid)
                for pid, nb in list(self.nearby.items()):
                    if _now() - nb['seen'] > 30:
                        del self.nearby[pid]
                        self.emit('nearby')
                for c in list(self.calls.values()):
                    self._call_tick(c)
                self.updater.tick()
                if self.cfg.get('tailscale', True) and n % 24 == 1:
                    threading.Thread(target=self._tailscale_scan, daemon=True).start()
            except Exception:
                traceback.print_exc()

    # -- texts -------------------------------------------------------------------------
    def _hist_path(self, pid):
        return os.path.join(self.dir, 'history', pid + '.jsonl')

    def history(self, pid, limit=300):
        with self.lock:
            if pid not in self.hist:
                entries, idx = [], {}
                try:
                    with open(self._hist_path(pid), encoding='utf-8') as f:
                        for line in f:
                            try:
                                e = json.loads(line)
                            except ValueError:
                                continue
                            if 'text' in e:
                                idx[e.get('mid')] = e
                                entries.append(e)
                            elif e.get('mid') in idx:
                                idx[e['mid']]['state'] = e.get('state')
                except OSError:
                    pass
                self.hist[pid] = entries
            return self.hist[pid][-limit:]

    def _hist_add(self, pid, entry):
        self.history(pid)
        with self.lock:
            self.hist[pid].append(entry)
            with open(self._hist_path(pid), 'a', encoding='utf-8') as f:
                f.write(json.dumps(entry) + '\n')

    def _hist_state(self, pid, mid, state):
        for e in reversed(self.history(pid)):
            if e.get('mid') == mid:
                if e.get('state') == state or e.get('state') == 'delivered':
                    return
                e['state'] = state
                break
        else:
            return
        with open(self._hist_path(pid), 'a', encoding='utf-8') as f:
            f.write(json.dumps({'mid': mid, 'state': state}) + '\n')
        self.emit('msg-state', id=pid, mid=mid, state=state)

    def note(self, pid, text):
        """A grey line in the conversation (nudges, calls)."""
        e = {'mid': _rid(), 'dir': 'sys', 'text': text, 'ts': _now()}
        self._hist_add(pid, e)
        self.emit('msg', id=pid, entry=e)

    def send_text(self, pid, text):
        text = str(text).strip()[:MAX_TEXT]
        if not text:
            return None
        if is_group(pid):
            return self._send_group(pid, text)
        e = {'mid': _rid(), 'dir': 'out', 'text': text, 'ts': _now(), 'state': 'sending'}
        self._hist_add(pid, e)
        self.emit('msg', id=pid, entry=e)
        with self.lock:
            self.outbox.setdefault(pid, []).append(e['mid'])
            self.save_outbox()
        if not self._flush(pid):
            self.connect(pid)
        return e

    def _wire_msg(self, e):
        return {'t': 'msg', 'mid': e['mid'], 'text': e['text'], 'ts': e['ts'], 'name': self.name}

    def _pending(self, pid):
        mids = set(self.outbox.get(pid) or [])
        return [e for e in self.history(pid) if e.get('mid') in mids]

    def _flush(self, pid):
        l = self.links.get(pid)
        if not l or l.closed:
            return False
        for e in self._pending(pid):
            if l.send(self._wire_msg(e)) and e.get('state') in ('sending', 'pending'):
                self._hist_state(pid, e['mid'], 'sent')
        return True

    def _mail_outbox(self, pid):
        pend = [e for e in self._pending(pid) if e.get('state') in ('sending', 'pending', 'sent')]
        if not pend:
            return
        pub = self.pub_of(pid)
        rooms = [r for r in self.rooms.values() if r.online]
        for e in pend:
            ok = False
            if pub:
                blob = b64(seal_mail(self.ident, pub, self._wire_msg(e)))
                for r in rooms:
                    ok = r.send({'t': 'mail', 'to': pid, 'd': blob}) or ok
            if ok:
                self._hist_state(pid, e['mid'], 'mailed')
                with self.lock:
                    if e['mid'] in self.outbox.get(pid, []):
                        self.outbox[pid].remove(e['mid'])
                    self.save_outbox()
            elif e.get('state') == 'sending':
                self._hist_state(pid, e['mid'], 'pending')

    def _got_msg(self, pid, m, link=None, via=''):
        mid = str(m.get('mid', ''))[:40]
        if link:
            link.send({'t': 'ack', 'mid': mid})
        key = (pid, mid)
        with self.lock:
            if key in self.seen:
                return
            self.seen[key] = 1
            while len(self.seen) > 5000:
                self.seen.popitem(last=False)
            for e in self.history(pid)[-500:]:
                if e.get('mid') == mid and e.get('dir') == 'in':
                    return
        try:
            ts = float(m.get('ts', _now()))
        except (TypeError, ValueError):
            ts = _now()
        e = {'mid': mid, 'dir': 'in', 'text': str(m.get('text', ''))[:MAX_TEXT], 'ts': ts, 'rx': _now()}
        if via:
            e['via'] = via
        self._hist_add(pid, e)
        self.emit('msg', id=pid, entry=e)

    def typing(self, pid):
        if is_group(pid):
            return
        l = self.links.get(pid)
        if l:
            l.send({'t': 'typing'})

    def nudge(self, pid):
        if is_group(pid):
            return False
        l = self.links.get(pid)
        if not l:
            return False
        l.send({'t': 'nudge'})
        self.note(pid, 'You sent a nudge.')
        return True

    # -- incoming JSON -------------------------------------------------------------------
    def _on_json(self, link, m):
        pid = link.peer_id
        t = m.get('t')
        if t and t[0] == 'g' and self._group_json(link, m):
            return
        if t == 'msg':
            self._got_msg(pid, m, link)
        elif t == 'ack':
            mid = m.get('mid')
            with self.lock:
                if mid in self.outbox.get(pid, []):
                    self.outbox[pid].remove(mid)
                    if not self.outbox[pid]:
                        del self.outbox[pid]
                    self.save_outbox()
            self._hist_state(pid, mid, 'delivered')
        elif t == 'pres':
            p = self.peers.setdefault(pid, {})
            st = m.get('status')
            p['status'] = st if st in ('online', 'away', 'busy', 'offline') else 'online'
            p['msg'] = str(m.get('msg', ''))[:200]
            if m.get('name'):
                p['name'] = str(m['name'])[:60]
            self.emit('presence', id=pid)
        elif t == 'typing':
            self.emit('typing', id=pid)
        elif t == 'nudge':
            self.note(pid, '%s sent you a nudge!' % self.display_name(pid))
            self.emit('nudge', id=pid)
        elif t and t.startswith('call'):
            self._call_msg(link, m)
        elif t and t.startswith('upd'):
            self.updater.on_msg(link, m)

    # -- calls ---------------------------------------------------------------------------
    def active_call(self):
        for gc in self.gcalls.values():
            if gc.state != 'ended':
                return gc
        for c in self.calls.values():
            if c.state in ('calling', 'ringing', 'active') and not c.gc:
                return c
        return None

    def call(self, pid):
        if is_group(pid):
            return self.group_call(pid)
        if self.active_call():
            raise ValueError('You are already on a call.')
        if pid not in self.links and not self.connect(pid, wait=True):
            raise ValueError('%s is not reachable right now.' % self.display_name(pid))
        link = self.links[pid]
        c = Call(self, _rid(8), pid, True, os.urandom(32))
        c.link = link
        self.calls[c.cid] = c
        link.send({'t': 'call', 'cid': c.cid, 'key': b64(c.key), 'codec': audio.CODEC, 'udp': self.port})
        self._call_event(c)
        return c

    def answer(self, cid):
        if cid in self.gcalls:
            return self._gc_answer(self.gcalls[cid])
        c = self.calls.get(cid)
        if not c or c.state != 'ringing':
            return
        c.link.send({'t': 'call-ok', 'cid': cid, 'udp': self.port})
        self._start_media(c)

    def decline(self, cid, reason='declined'):
        if cid in self.gcalls:
            return self._gc_decline(self.gcalls[cid], reason)
        c = self.calls.get(cid)
        if not c or c.state != 'ringing':
            return
        c.link.send({'t': 'call-no', 'cid': cid, 'reason': reason})
        self._end_call(c, reason)

    def hangup(self, cid):
        if cid in self.gcalls:
            return self._gc_hangup(self.gcalls[cid])
        c = self.calls.get(cid)
        if not c or c.state == 'ended':
            return
        if c.link:
            c.link.send({'t': 'call-end', 'cid': cid})
        self._end_call(c, 'hung up' if c.state == 'active' else 'cancelled')

    def mute(self, cid, on=None):
        c = self.gcalls.get(cid) or self.calls.get(cid)
        if c and c.audio:
            c.audio.muted = (not c.audio.muted) if on is None else bool(on)
            self._call_event(c)

    def _call_event(self, c):
        if c.gc:
            return self._gc_event(c.gc)
        self.emit('call', **c.info())

    def _start_media(self, c):
        c.state = 'active'
        c.started = _now()
        c.audio = audio.AudioSession(c.send_frame, self.audio_backend)
        c.audio.start()
        self._call_event(c)

    def _end_call(self, c, reason):
        if c.gc:
            c.state, c.reason = 'ended', reason
            self._leg_ended(c, reason)
            threading.Timer(10, lambda: self.calls.pop(c.cid, None)).start()
            return
        if c.state == 'ended':
            return
        was_active = c.state == 'active'
        c.state, c.reason = 'ended', reason
        if c.audio:
            c.audio.stop()
        if was_active:
            d = int(c.duration)
            self.note(c.pid, 'Call ended (%d:%02d).' % (d // 60, d % 60))
        elif c.outgoing:
            self.note(c.pid, 'Call not answered (%s).' % reason)
        else:
            self.note(c.pid, 'Missed call from %s.' % self.display_name(c.pid) if reason in ('cancelled', 'no answer')
                      else 'Call %s.' % reason)
        self._call_event(c)
        threading.Timer(10, lambda: self.calls.pop(c.cid, None)).start()

    def _udp_target(self, link, m):
        if link.kind != 'direct' or not link.pipe.addr:
            return None
        try:
            port = int(m.get('udp'))
        except (TypeError, ValueError):
            return None
        return (link.pipe.addr[0], port)

    def _call_msg(self, link, m):
        t, cid = m.get('t'), str(m.get('cid', ''))
        c = self.calls.get(cid)
        if t == 'call':
            if c or len(cid) != 16:
                return
            try:
                key = unb64(m.get('key', ''))
                assert len(key) == 32
            except (ValueError, AssertionError):
                return
            c = Call(self, cid, link.peer_id, False, key)
            c.link = link
            c.udp_peer = self._udp_target(link, m)
            c.use_udp = c.udp_peer is not None
            if m.get('gcid'):
                self._gc_incoming(link, m, c)
                return
            self.calls[cid] = c
            if self.active_call() is not c or self.cfg.get('status') == 'busy':
                link.send({'t': 'call-no', 'cid': cid, 'reason': 'busy'})
                c.state = 'ended'
                self.note(c.pid, 'Missed call from %s (you were busy).' % self.display_name(c.pid))
                return
            self._call_event(c)
            return
        if not c or c.link is not link and c.pid != link.peer_id:
            return
        if t == 'call-ok' and c.outgoing and c.state == 'calling':
            c.udp_peer = self._udp_target(link, m)
            c.use_udp = c.udp_peer is not None
            if c.gc:
                self._leg_ok(c, link)
            else:
                self._start_media(c)
        elif t == 'call-no':
            self._end_call(c, str(m.get('reason') or 'declined')[:40])
        elif t == 'call-end':
            self._end_call(c, 'hung up' if c.state == 'active' else ('cancelled' if not c.outgoing else 'ended'))
        elif t == 'call-tcp':
            c.use_udp = False
            self._call_event(c)

    def _call_tick(self, c):
        if c.state in ('calling', 'ringing') and _now() - c.t0 > RING_TIMEOUT:
            if c.outgoing:
                self.hangup(c.cid)
            else:
                self._end_call(c, 'no answer')
        elif c.state == 'active':
            if not c.asked_tcp and c.duration > 2.5 and c.udp_rx == 0 and c.rx == 0 and c.link:
                c.asked_tcp = True                 # nothing arrives over UDP: ask for TCP
                c.link.send({'t': 'call-tcp', 'cid': c.cid})
            self._call_event(c)

    def _on_voice_link(self, link, data):
        self._voice_in(data, udp=False)

    def _voice_in(self, data, udp):
        if len(data) < 12 + 16:
            return
        cid, seq, ct = data[:8].hex(), int.from_bytes(data[8:12], 'big'), data[12:]
        c = self.calls.get(cid)
        if c and c.state == 'active':
            c.recv_frame(seq, ct, udp)

    def _udp_rx(self):
        while self.running:
            try:
                data, _a = self.udp.recvfrom(4096)
            except OSError:
                if not self.running:
                    return
                time.sleep(0.2)
                continue
            if data[:2] == b'PK':
                self._voice_in(data[2:], udp=True)

    # -- for UIs ------------------------------------------------------------------------
    def buddy_rows(self):
        """Everything a buddy list needs, sorted: [{id, name, group, status, msg, via, buddy, unread}]."""
        rows = []
        in_groups = {p for g in self.groups.values() for p in g['members']}
        ids = set(self.buddies) | set(self.nearby) | {p for p in self.links if p not in in_groups}
        for pid in ids:
            st, msg, via = self.presence(pid)
            b = self.buddies.get(pid)
            if b:
                group = b.get('group') or 'Buddies'
            elif pid in self.nearby:
                group = 'Tailnet' if self.nearby[pid]['via'] == 'tailnet' else 'Nearby'
            else:
                group = 'Strangers'
            rows.append({'id': pid, 'name': self.display_name(pid), 'group': group, 'status': st,
                         'msg': msg, 'via': via, 'buddy': bool(b)})
        order = {'online': 0, 'busy': 1, 'away': 2, 'offline': 3}
        rows.sort(key=lambda r: (r['group'] != 'Buddies', r['group'], order.get(r['status'], 4), r['name'].lower()))
        return rows + self.group_rows()

    def room_rows(self):
        return [{'addr': a, 'state': r.state, 'error': r.error, 'name': r.info.get('name') or a,
                 'motd': r.info.get('motd') or '', 'users': r.info.get('users'), 'id': r.room_id,
                 'channels': r.info.get('channels') or [], 'joined': sorted(r.joined)} for a, r in self.rooms.items()]
