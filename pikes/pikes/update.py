"""Pikes updates, peer to peer.

A release is a zip plus a signed manifest. Only the holder of the release key
(see tools/release.py) can make one, so it doesn't matter who hands it to you:
a buddy, a Pikes Room, or a plain web address. Every node that installs a
release keeps a copy and passes it on, so updates spread with no server.

    {"pikes_update": 1, "version": "1.1", "file": "pikes-1.1.zip",
     "size": 123456, "sha256": "...", "date": 1763200000, "notes": "...",
     "sig": "<b64 ed25519 over the canonical JSON without sig>"}

Link messages: upd-q (have one?), upd {m}, upd-get {v}, upd-blob {m, d}.
A Room started with --updates DIR puts its manifest in reg-ok as `upd`.
"""
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import zipfile

from . import __version__
from .ids import b64, unb64, verify

# Public keys allowed to sign releases. The private half lives with whoever
# publishes Pikes (~/.pikes-release/release_key.json), never in this folder.
RELEASE_KEYS = ['XD6jqrw2bDdsMp0IpnNi/Kk5MA2qzmoqMZnX0GSkoOE=']

TOP = 'Pikes/'               # every path in a release zip is under this folder
MAX_ZIP = 640 * 1024         # must fit in one link frame after base64
ALLOWED = ('pikes.py', 'pikes-room.py', 'README.md', 'PROTOCOL.md', 'requirements.txt',
           'pikes/', 'cos/', 'tools/', 'tests/')
CHECK_EVERY = 6 * 3600


def vtuple(v):
    try:
        return tuple(int(x) for x in str(v).split('.'))
    except ValueError:
        return (0,)


def newer(a, b):
    return vtuple(a) > vtuple(b)


def canon(m):
    return json.dumps({k: v for k, v in m.items() if k != 'sig'}, sort_keys=True, separators=(',', ':')).encode()


def sign_manifest(m, signing_key):
    m = dict(m)
    m['sig'] = b64(signing_key.sign(canon(m)).signature)
    return m


def check_manifest(m):
    """True if a trusted release key signed this manifest."""
    if not isinstance(m, dict) or m.get('pikes_update') != 1 or not m.get('version'):
        return False
    try:
        sig = unb64(m.get('sig', ''))
    except Exception:
        return False
    return any(verify(unb64(k), canon(m), sig) for k in RELEASE_KEYS)


def check_blob(m, blob):
    return check_manifest(m) and len(blob) == m.get('size') and hashlib.sha256(blob).hexdigest() == m.get('sha256')


def install_dir():
    """The folder holding pikes.py, if this is a normal (zip) install of Pikes."""
    d = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return d if os.path.isfile(os.path.join(d, 'pikes.py')) else None


def _safe(name):
    if not name.startswith(TOP) or name.endswith('/'):
        return None
    rel = name[len(TOP):]
    parts = rel.split('/')
    if not rel or rel.startswith('/') or '\\' in rel or any(p in ('', '.', '..') for p in parts) or ':' in rel:
        return None
    if not any(rel == a or (a.endswith('/') and rel.startswith(a)) for a in ALLOWED):
        return None
    return rel


def apply_zip(blob, target):
    """Unpack a verified release over the install in `target`, keeping a backup.
    All or nothing: if anything fails the old files are put back."""
    work = os.path.join(target, '.pikes-update')
    stage = os.path.join(work, 'new')
    backup = os.path.join(work, 'backup')
    for d in (stage, backup):
        shutil.rmtree(d, ignore_errors=True)
        os.makedirs(d)
    files = []
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        total = 0
        for info in z.infolist():
            if info.is_dir():
                continue
            rel = _safe(info.filename)
            if rel is None:
                raise ValueError('unexpected file in update: %r' % info.filename)
            total += info.file_size
            if total > 20 * 1024 * 1024:
                raise ValueError('update is too big when unpacked')
            dst = os.path.join(stage, *rel.split('/'))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with z.open(info) as src, open(dst, 'wb') as out:
                shutil.copyfileobj(src, out)
            files.append(rel)
    if 'pikes.py' not in files or 'pikes/__init__.py' not in files:
        raise ValueError('update is missing pikes.py')
    done = []
    try:
        for rel in files:
            live = os.path.join(target, *rel.split('/'))
            if os.path.exists(live):
                b = os.path.join(backup, *rel.split('/'))
                os.makedirs(os.path.dirname(b), exist_ok=True)
                shutil.copy2(live, b)
            os.makedirs(os.path.dirname(live), exist_ok=True)
            os.replace(os.path.join(stage, *rel.split('/')), live)
            done.append(rel)
    except Exception:
        for rel in done:
            b = os.path.join(backup, *rel.split('/'))
            live = os.path.join(target, *rel.split('/'))
            try:
                if os.path.exists(b):
                    shutil.copy2(b, live)
                else:
                    os.remove(live)
            except OSError:
                pass
        raise
    shutil.rmtree(stage, ignore_errors=True)
    return files


def relaunch(args):
    """Start Pikes again from the (updated) install and end this process."""
    script = os.path.join(install_dir() or '.', 'pikes.py')
    cmd = [sys.executable, script] + list(args)
    if sys.platform == 'win32':
        subprocess.Popen(cmd, close_fds=True, creationflags=0x00000008)   # DETACHED_PROCESS
        os._exit(0)
    os.execv(sys.executable, cmd)


class Updater:
    """Lives inside a Node. Fetches, checks and installs releases, and serves
    the one it has to anyone who asks."""

    def __init__(self, node):
        self.node = node
        self.dir = os.path.join(node.dir, 'updates')
        self.target = install_dir()
        self.have = None              # manifest of the verified release we can hand out
        self.installed = None         # version installed but not running yet
        self.busy_until = 0
        self.bad = {}
        self.last_check = 0
        self.lock = threading.Lock()
        m = self._load_json(os.path.join(self.dir, 'manifest.json'))
        if m and check_manifest(m) and os.path.isfile(os.path.join(self.dir, 'release.zip')):
            self.have = m

    # -- state ---------------------------------------------------------------------
    @property
    def enabled(self):
        return bool(self.target) and self.node.cfg.get('auto_update', True)

    @property
    def version(self):
        """The newest version this computer has: running or waiting for a restart."""
        return self.installed if self.installed and newer(self.installed, __version__) else __version__

    def wants(self, m):
        return (self.enabled and check_manifest(m) and newer(m['version'], self.version)
                and time.time() - self.bad.get(m['version'], 0) > 3600
                and time.time() > self.busy_until)

    @staticmethod
    def _load_json(p):
        try:
            with open(p, encoding='utf-8') as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def blob(self):
        if not self.have:
            return None
        try:
            with open(os.path.join(self.dir, 'release.zip'), 'rb') as f:
                b = f.read()
            return b if check_blob(self.have, b) else None
        except OSError:
            return None

    def keep(self, m, blob):
        """Store a verified release so we can pass it on."""
        if not check_blob(m, blob) or (self.have and not newer(m['version'], self.have['version'])):
            return
        os.makedirs(self.dir, exist_ok=True)
        with open(os.path.join(self.dir, 'release.zip.tmp'), 'wb') as f:
            f.write(blob)
        os.replace(os.path.join(self.dir, 'release.zip.tmp'), os.path.join(self.dir, 'release.zip'))
        with open(os.path.join(self.dir, 'manifest.json'), 'w', encoding='utf-8') as f:
            json.dump(m, f)
        self.have = m

    # -- hooks the node calls ----------------------------------------------------------
    def on_peer(self, link):
        if self.enabled and newer(link.hello.get('rel') or link.hello.get('v', '0'), self.version):
            link.send({'t': 'upd-q'})

    def on_room(self, room, m):
        if m and self.wants(m):
            self.busy_until = time.time() + 120
            room.send({'t': 'upd-get', 'v': m['version']})

    def on_msg(self, src, m):
        """src is a Link or a RoomConn; both have .send()."""
        t = m.get('t')
        if t == 'upd-q':
            if self.have:
                src.send({'t': 'upd', 'm': self.have})
        elif t == 'upd':
            mm = m.get('m')
            if self.wants(mm):
                self.busy_until = time.time() + 120
                src.send({'t': 'upd-get', 'v': mm['version']})
        elif t == 'upd-get':
            b = self.blob()
            if b and self.have['version'] == m.get('v'):
                src.send({'t': 'upd-blob', 'm': self.have, 'd': b64(b)})
        elif t == 'upd-blob':
            try:
                mm, blob = m.get('m'), unb64(m.get('d', ''))
            except Exception:
                return
            threading.Thread(target=self.install, args=(mm, blob), daemon=True, name='pikes-update').start()

    def tick(self):
        """Called by the node every few seconds: check web addresses now and then."""
        urls = self.node.cfg.get('update_urls') or []
        if urls and self.enabled and time.time() - self.last_check > CHECK_EVERY:
            self.last_check = time.time()
            threading.Thread(target=self.check_urls, daemon=True, name='pikes-update-url').start()

    def check_now(self):
        """Ask everyone we're connected to, every Room, and every update address."""
        self.last_check = 0
        self.busy_until = 0
        for l in list(self.node.links.values()):
            l.send({'t': 'upd-q'})
        for r in list(self.node.rooms.values()):
            if r.online:
                r.send({'t': 'upd-q'})
        threading.Thread(target=self.check_urls, daemon=True, name='pikes-update-url').start()

    def check_urls(self):
        for base in self.node.cfg.get('update_urls') or []:
            try:
                base = base if base.endswith('/') else base + '/'
                if base.endswith('manifest.json/'):
                    base = base[:-len('manifest.json/')]
                with urllib.request.urlopen(base + 'manifest.json', timeout=15) as r:
                    m = json.loads(r.read(64 * 1024))
                if not self.wants(m):
                    continue
                with urllib.request.urlopen(base + os.path.basename(m['file']), timeout=60) as r:
                    blob = r.read(MAX_ZIP + 1)
                self.install(m, blob)
                return
            except Exception as e:
                self.node.log('update check at %s failed: %s' % (base, e))

    # -- installing -------------------------------------------------------------------------
    def install(self, m, blob):
        with self.lock:
            if not self.wants_now(m):
                return
            v = m['version']
            try:
                if not check_blob(m, blob):
                    raise ValueError('the download does not match the signed release')
                self.node.emit('update', state='installing', version=v)
                apply_zip(blob, self.target)
                self.keep(m, blob)
                self.installed = v
                self.node.log('Pikes %s installed; it starts next time Pikes restarts' % v)
                self.node.emit('update', state='ready', version=v, notes=str(m.get('notes', ''))[:500])
            except Exception as e:
                traceback.print_exc()
                self.bad[v] = time.time()
                self.node.emit('update', state='failed', version=v, error=str(e))
            finally:
                self.busy_until = 0

    def wants_now(self, m):
        return self.enabled and check_manifest(m) and newer(m['version'], self.version) \
            and time.time() - self.bad.get(m['version'], 0) > 3600
