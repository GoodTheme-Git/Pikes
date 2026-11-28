"""A Pikes Room: an optional little server that anyone can run.

It helps nodes that can't see each other directly:
  * presence  - who's online, for the people who watch them
  * lookup    - "where is ABCD-...?" -> their public key and addresses
  * relay     - forwards a pipe between two nodes (contents are end-to-end
                encrypted; the Room cannot read them)
  * mail      - keeps sealed messages for people who are offline
  * channels  - group chat rooms (#general...). These are NOT end-to-end
                encrypted: whoever runs the Room can read channel messages.

    python3 pikes-room.py --name "Pikes Peak" [--password secret] [--port 14116]
"""
import argparse
import collections
import hmac
import json
import os
import re
import socket
import sys
import threading
import time

from . import ROOM_PORT, __version__, discovery
from .ids import Identity, b64, norm_id
from .wire import Link, SocketPipe

CHAN_RE = re.compile(r'^#?[a-z0-9_-]{1,32}$')
MAIL_PER_USER = 300
MAIL_MAX = 64 * 1024
MAIL_DAYS = 14
RELAY_BYTES_PER_S = 256 * 1024


class Client:
    def __init__(self, link):
        self.link = link
        self.id = link.peer_id
        self.reg = False
        self.name = ''
        self.status = 'online'
        self.msg = ''
        self.addrs = []
        self.listed = False
        self.watch = set()
        self.chans = set()
        self.bucket = RELAY_BYTES_PER_S
        self.bucket_t = time.monotonic()

    @property
    def visible(self):
        return self.status != 'offline'

    def allow(self, n):
        now = time.monotonic()
        self.bucket = min(RELAY_BYTES_PER_S * 2, self.bucket + (now - self.bucket_t) * RELAY_BYTES_PER_S)
        self.bucket_t = now
        if self.bucket < n:
            return False
        self.bucket -= n
        return True


class Room:
    def __init__(self, data='~/.pikes-room', name='Pikes Room', motd='', password='', host='0.0.0.0',
                 port=ROOM_PORT, max_users=500, log=print):
        self.dir = os.path.abspath(os.path.expanduser(data))
        os.makedirs(self.dir, exist_ok=True)
        self.ident = Identity.load_or_create(os.path.join(self.dir, 'room_identity.json'))
        self.id = self.ident.id
        self.name, self.motd, self.password = name, motd, password
        self.host, self.port, self.max_users = host, port, max_users
        self.log = log
        self.updates = ''             # folder with manifest.json + release zip to hand out
        self._rel = (None, None)      # (mtime, (manifest, blob))
        self.clients = {}
        self.watchers = collections.defaultdict(set)
        self.chans = collections.defaultdict(lambda: {'members': set(), 'backlog': collections.deque(maxlen=50)})
        self.lock = threading.RLock()
        self.mail_path = os.path.join(self.dir, 'mail.json')
        self.pubs_path = os.path.join(self.dir, 'pubs.json')
        self.mail = self._load(self.mail_path)
        self.pubs = self._load(self.pubs_path)
        self.running = False
        self.server = None

    @staticmethod
    def _load(p):
        try:
            with open(p, encoding='utf-8') as f:
                v = json.load(f)
            return v if isinstance(v, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, p, obj):
        tmp = p + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(obj, f)
        os.replace(tmp, p)

    # -- running ------------------------------------------------------------------------
    def start(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((self.host, self.port))
        s.listen(64)
        self.server = s
        self.port = s.getsockname()[1]
        self.running = True
        threading.Thread(target=self._accept, daemon=True, name='room-accept').start()
        threading.Thread(target=self._janitor, daemon=True, name='room-janitor').start()
        return self

    def stop(self):
        self.running = False
        try:
            self.server.close()
        except OSError:
            pass
        for c in list(self.clients.values()):
            c.link.close('room closing')

    def _accept(self):
        while self.running:
            try:
                sock, addr = self.server.accept()
            except OSError:
                if not self.running:
                    return
                time.sleep(0.5)
                continue
            link = Link(self.ident, SocketPipe(sock, addr[:2]),
                        {'role': 'room', 'name': self.name, 'v': __version__})
            link.on_json = self._on_json
            link.on_close = self._on_close
            link.start()
            threading.Timer(15, lambda l=link: (not l.data.get('client')) and l.close('no sign-in')).start()

    def _janitor(self):
        while self.running:
            time.sleep(3600)
            cut = time.time() - MAIL_DAYS * 86400
            with self.lock:
                for k in list(self.mail):
                    self.mail[k] = [m for m in self.mail[k] if m['ts'] > cut]
                    if not self.mail[k]:
                        del self.mail[k]
                self._save(self.mail_path, self.mail)

    # -- helpers ------------------------------------------------------------------------
    def _pres(self, c, online=None):
        on = c.visible if online is None else online
        m = {'t': 'pres', 'id': c.id, 'online': on, 'pub': b64(c.link.peer_pub)}
        if on:
            m.update({'name': c.name, 'status': c.status, 'msg': c.msg})
        return m

    def _tell_watchers(self, c, online=None):
        m = self._pres(c, online)
        for w in list(self.watchers.get(c.id, ())):
            wc = self.clients.get(w)
            if wc:
                wc.link.send(m)

    def _release(self):
        """The release in --updates, re-read whenever its manifest changes.
        Nodes check the signature themselves; we only skip obvious junk."""
        if not self.updates:
            return None
        from . import update
        d = os.path.abspath(os.path.expanduser(self.updates))
        try:
            mt = os.path.getmtime(os.path.join(d, 'manifest.json'))
            if mt != self._rel[0]:
                with open(os.path.join(d, 'manifest.json'), encoding='utf-8') as f:
                    m = json.load(f)
                with open(os.path.join(d, os.path.basename(m['file'])), 'rb') as f:
                    blob = f.read(update.MAX_ZIP + 1)
                ok = update.check_blob(m, blob)
                self._rel = (mt, (m, blob) if ok else None)
                self.log('handing out Pikes %s' % m.get('version') if ok else 'release in %s is not validly signed' % d)
        except (OSError, ValueError, KeyError) as e:
            if self._rel[0] != 'err':
                self.log('no release in %s: %s' % (d, e))
            self._rel = ('err', None)
        return self._rel[1]

    # -- protocol -----------------------------------------------------------------------
    def _on_json(self, link, m):
        try:
            self._handle(link, m)
        except Exception as e:
            self.log('error from %s: %r' % (link.peer_id, e))

    def _handle(self, link, m):
        t = m.get('t')
        c = link.data.get('client')
        if t == 'reg':
            if self.password and not hmac.compare_digest(str(m.get('key', '')), self.password):
                link.send({'t': 'reg-no', 'why': 'wrong Room password'})
                link.close('bad password')
                return
            with self.lock:
                if len(self.clients) >= self.max_users and link.peer_id not in self.clients:
                    link.send({'t': 'reg-no', 'why': 'the Room is full'})
                    link.close('full')
                    return
                old = self.clients.get(link.peer_id)
                c = Client(link)
                link.data['client'] = c
                self.clients[c.id] = c
                self._apply(c, m, link)
                c.reg = True
                if self.pubs.get(c.id) != b64(link.peer_pub):
                    self.pubs[c.id] = b64(link.peer_pub)
                    self._save(self.pubs_path, self.pubs)
                mail = self.mail.pop(c.id, [])
                if mail:
                    self._save(self.mail_path, self.mail)
            if old and old.link is not link:
                old.link.data['replaced'] = True
                old.link.send({'t': 'notice', 'text': 'Signed in somewhere else.'})
                old.link.close('signed in elsewhere')
            ok = {'t': 'reg-ok', 'name': self.name, 'motd': self.motd, 'users': len(self.clients),
                  'you': link.pipe.addr[0] if link.pipe.addr else '', 'channels': self._chan_list()}
            rel = self._release()
            if rel:
                ok['upd'] = rel[0]
            link.send(ok)
            for mm in mail:
                link.send({'t': 'mail', 'd': mm['d']})
            self._tell_watchers(c)
            self.log('+ %s %s (%s)' % (c.id, c.name, link.pipe.addr[0] if link.pipe.addr else '?'))
            return
        if not c:
            return
        if t == 'set':
            was = c.visible
            self._apply(c, m, link)
            if c.visible or was:
                self._tell_watchers(c)
        elif t in ('upd-q', 'upd-get'):
            rel = self._release()
            if rel and t == 'upd-q':
                link.send({'t': 'upd', 'm': rel[0]})
            elif rel and m.get('v') == rel[0].get('version'):
                link.send({'t': 'upd-blob', 'm': rel[0], 'd': b64(rel[1])})
        elif t == 'ping':
            pass
        elif t == 'watch':
            ids = [i for i in (norm_id(x) for x in (m.get('ids') or [])[:1000]) if i]
            with self.lock:
                for i in c.watch - set(ids):
                    self.watchers[i].discard(c.id)
                c.watch = set(ids)
                for i in ids:
                    self.watchers[i].add(c.id)
            for i in ids:
                o = self.clients.get(i)
                if o and o.reg and o.visible:
                    link.send(self._pres(o))
        elif t == 'look':
            q = norm_id(m.get('q'))
            o = self.clients.get(q) if q else None
            r = {'t': 'look-r', 'q': m.get('q'), 'online': bool(o and o.reg and o.visible)}
            if r['online']:
                r.update({'name': o.name, 'status': o.status, 'msg': o.msg, 'addrs': o.addrs})
            if q and (o or q in self.pubs):
                r['pub'] = b64(o.link.peer_pub) if o else self.pubs[q]
            link.send(r)
        elif t == 'relay':
            to = norm_id(m.get('to'))
            ch = str(m.get('ch', ''))[:16]
            o = self.clients.get(to) if to else None
            d = m.get('d', '')
            if not o or not o.reg:
                if not m.get('end'):
                    link.send({'t': 'relay', 'from': to or m.get('to'), 'ch': ch, 'end': 1})
                return
            if not c.allow(len(d)):
                return                       # over the limit: drop (voice survives, texts resend)
            out = {'t': 'relay', 'from': c.id, 'ch': ch}
            if m.get('end'):
                out['end'] = 1
            else:
                out['d'] = d
            o.link.send(out)
        elif t == 'mail':
            to = norm_id(m.get('to'))
            d = str(m.get('d', ''))
            if not to or len(d) > MAIL_MAX:
                return
            o = self.clients.get(to)
            if o and o.reg:
                o.link.send({'t': 'mail', 'd': d})
                return
            with self.lock:
                box = self.mail.setdefault(to, [])
                box.append({'d': d, 'ts': time.time(), 'from': c.id})
                del box[:-MAIL_PER_USER]
                self._save(self.mail_path, self.mail)
        elif t == 'join':
            ch = self._chan(m.get('ch'))
            if not ch:
                return
            with self.lock:
                room = self.chans[ch]
                room['members'].add(c.id)
                c.chans.add(ch)
            for old in list(room['backlog']):
                link.send(dict(old, backlog=1))
            self._chan_say(ch, c, '', kind='join')
        elif t == 'part':
            ch = self._chan(m.get('ch'))
            if ch and ch in c.chans:
                self._chan_say(ch, c, '', kind='part')
                self._part(c, ch)
        elif t == 'say':
            ch = self._chan(m.get('ch'))
            text = str(m.get('text', '')).strip()[:2000]
            if ch and text and ch in c.chans:
                self._chan_say(ch, c, text)
        elif t == 'chans':
            link.send({'t': 'chans-r', 'channels': self._chan_list()})
        elif t == 'who':
            users = [{'id': o.id, 'name': o.name, 'status': o.status, 'msg': o.msg}
                     for o in self.clients.values() if o.reg and o.listed and o.visible]
            link.send({'t': 'who-r', 'users': users[:500]})

    def _apply(self, c, m, link):
        c.name = str(m.get('name') or c.name or '')[:60]
        st = m.get('status')
        c.status = st if st in ('online', 'away', 'busy', 'offline') else c.status
        c.msg = str(m.get('msg', c.msg) or '')[:200]
        c.listed = bool(m.get('listed', c.listed))
        addrs = [str(a)[:80] for a in (m.get('addrs') or [])[:12]]
        port = link.hello.get('port')
        ip = link.pipe.addr[0] if link.pipe.addr else None
        if ip and port and c.status != 'offline':
            seen = '%s:%s' % (ip, port)
            if seen not in addrs:
                addrs.insert(0, seen)
        c.addrs = addrs

    def _chan(self, ch):
        ch = str(ch or '').strip().lower()
        if not CHAN_RE.match(ch):
            return None
        return ch if ch.startswith('#') else '#' + ch

    def _chan_list(self):
        return sorted([{'ch': k, 'n': len(v['members'])} for k, v in self.chans.items() if v['members']],
                      key=lambda x: -x['n'])[:100] or [{'ch': '#general', 'n': 0}]

    def _chan_say(self, ch, c, text, kind='say'):
        msg = {'t': 'chan', 'ch': ch, 'from': c.id, 'name': c.name, 'text': text, 'kind': kind, 'ts': time.time()}
        room = self.chans[ch]
        if kind == 'say':
            room['backlog'].append(msg)
        for mid in list(room['members']):
            o = self.clients.get(mid)
            if o:
                o.link.send(msg)

    def _part(self, c, ch):
        with self.lock:
            c.chans.discard(ch)
            room = self.chans.get(ch)
            if room:
                room['members'].discard(c.id)
                if not room['members'] and not room['backlog']:
                    del self.chans[ch]

    def _on_close(self, link):
        c = link.data.get('client')
        if not c:
            return
        with self.lock:
            if self.clients.get(c.id) is c:
                del self.clients[c.id]
            else:
                return
            for i in c.watch:
                self.watchers[i].discard(c.id)
        for ch in list(c.chans):
            self._chan_say(ch, c, '', kind='part')
            self._part(c, ch)
        self._tell_watchers(c, online=False)
        self.log('- %s %s' % (c.id, c.name))


def main(argv=None):
    ap = argparse.ArgumentParser(prog='pikes-room', description='Run a Pikes Room that anyone can join.')
    ap.add_argument('--name', default='Pikes Room', help='what people see')
    ap.add_argument('--motd', default='', help='message of the day')
    ap.add_argument('--password', default=os.environ.get('PIKES_ROOM_PASSWORD', ''),
                    help='only people with this password can join (or set PIKES_ROOM_PASSWORD)')
    ap.add_argument('--host', default='0.0.0.0', help='address to listen on (use your tailscale IP for tailnet-only)')
    ap.add_argument('--port', type=int, default=ROOM_PORT)
    ap.add_argument('--data', default='~/.pikes-room', help='where the Room keeps its key and mail')
    ap.add_argument('--max-users', type=int, default=500)
    ap.add_argument('--updates', default='', help='a folder with a Pikes release (manifest.json + zip) to hand out to everyone')
    a = ap.parse_args(argv)
    stamp = lambda s: print(time.strftime('%H:%M:%S ') + s, flush=True)
    room = Room(a.data, a.name, a.motd, a.password, a.host, a.port, a.max_users, log=stamp)
    room.updates = a.updates
    room.start()
    print('=' * 64)
    print('  Pikes Room "%s" is open  (Pikes %s)' % (room.name, __version__))
    print('  Room ID: %s' % room.id)
    print('  Password: %s' % ('yes' if room.password else 'none, anyone can join'))
    print('  People add it in Pikes > Rooms with one of these:')
    ts = discovery.tailscale_status()
    for ip in (ts or {}).get('self', []):
        print('      %s:%d#%s   (tailnet)' % (ip, room.port, room.id))
    for ip in discovery.local_ips():
        print('      %s:%d#%s' % (ip, room.port, room.id))
    print('  (the #ID part pins this Room so nobody can pretend to be it)')
    print('=' * 64, flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        room.stop()


if __name__ == '__main__':
    sys.exit(main())
