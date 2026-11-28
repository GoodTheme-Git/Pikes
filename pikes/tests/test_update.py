"""Updates and the background service."""
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import nacl.signing  # noqa: E402

from pikes import __version__, service, update  # noqa: E402
from pikes.ids import b64  # noqa: E402
from pikes.room import Room  # noqa: E402
from test_pikes import node, wait  # noqa: E402

KEY = nacl.signing.SigningKey.generate()


def make_release(version, files=None, key=KEY):
    files = files or {'pikes.py': '# new launcher %s\n' % version,
                      'pikes/__init__.py': "__version__ = '%s'\n" % version,
                      'pikes/extra.py': 'X = 1\n'}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as z:
        for name, body in files.items():
            z.writestr(name if name.startswith('/') or name.startswith('..') else update.TOP + name, body)
    blob = buf.getvalue()
    m = update.sign_manifest({'pikes_update': 1, 'version': version, 'file': 'pikes-%s.zip' % version,
                              'size': len(blob), 'sha256': hashlib.sha256(blob).hexdigest(),
                              'date': int(time.time()), 'notes': 'test'}, key)
    return m, blob


def fake_install(tmp, name):
    d = os.path.join(tmp, name)
    os.makedirs(os.path.join(d, 'pikes'))
    open(os.path.join(d, 'pikes.py'), 'w').write('# old\n')
    open(os.path.join(d, 'pikes', '__init__.py'), 'w').write("__version__ = '%s'\n" % __version__)
    return d


class TestUpdate(unittest.TestCase):
    def setUp(self):
        update.RELEASE_KEYS.append(b64(bytes(KEY.verify_key)))
        self.tmp = tempfile.mkdtemp(prefix='pikes-upd-')
        self.nodes = []
        self.room = None

    def tearDown(self):
        update.RELEASE_KEYS.remove(b64(bytes(KEY.verify_key)))
        for n in self.nodes:
            n.stop()
        if self.room:
            self.room.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def mk(self, name, target=None):
        n = node(self.tmp, name)
        n.updater.target = target
        self.nodes.append(n)
        return n

    def test_signatures(self):
        m, blob = make_release('99.0')
        self.assertTrue(update.check_blob(m, blob))
        self.assertFalse(update.check_blob(m, blob + b'x'))
        forged = dict(m, version='99.1')
        self.assertFalse(update.check_manifest(forged))
        other, oblob = make_release('99.0', key=nacl.signing.SigningKey.generate())
        self.assertFalse(update.check_blob(other, oblob))
        self.assertTrue(update.newer('1.10', '1.9'))
        self.assertFalse(update.newer('1.0', '1.0'))

    def test_bad_paths_refused(self):
        for evil in ('../escape.py', '/etc/x', 'pikes/../../x.py', 'evil.sh'):
            d = fake_install(self.tmp, 'i' + str(abs(hash(evil))))
            files = {'pikes.py': '#', 'pikes/__init__.py': "__version__='9'", evil: 'bad'}
            m, blob = make_release('99.0', files)
            with self.assertRaises(ValueError):
                update.apply_zip(blob, d)
            self.assertEqual(open(os.path.join(d, 'pikes.py')).read(), '# old\n')

    def test_spreads_peer_to_peer(self):
        """alice has 99.0; bob gets it from alice; carol gets it from bob."""
        m, blob = make_release('99.0')
        a = self.mk('alice')
        a.updater.keep(m, blob)
        a.cfg['auto_update'] = False
        bdir, cdir = fake_install(self.tmp, 'bob-install'), fake_install(self.tmp, 'carol-install')
        b, c = self.mk('bob', bdir), self.mk('carol', cdir)
        b.add_buddy('127.0.0.1:%d' % a.port)
        self.assertTrue(wait(lambda: b.rec.kinds('update') and b.rec.kinds('update')[-1]['state'] == 'ready', 15))
        self.assertEqual(open(os.path.join(bdir, 'pikes.py')).read(), '# new launcher 99.0\n')
        self.assertTrue(os.path.isfile(os.path.join(bdir, 'pikes', 'extra.py')))
        self.assertEqual(open(os.path.join(bdir, '.pikes-update', 'backup', 'pikes.py')).read(), '# old\n')
        self.assertEqual(b.updater.version, '99.0')
        # bob hands it on, even though he is still running the old code
        c.add_buddy('127.0.0.1:%d' % b.port)
        self.assertTrue(wait(lambda: any(e['state'] == 'ready' for e in c.rec.kinds('update')), 15))
        self.assertEqual(open(os.path.join(cdir, 'pikes', '__init__.py')).read(), "__version__ = '99.0'\n")

    def test_forged_release_ignored(self):
        m, blob = make_release('99.0', key=nacl.signing.SigningKey.generate())
        a = self.mk('alice')
        os.makedirs(a.updater.dir, exist_ok=True)
        open(os.path.join(a.updater.dir, 'release.zip'), 'wb').write(blob)
        json.dump(m, open(os.path.join(a.updater.dir, 'manifest.json'), 'w'))
        a.updater.have = m                       # pretend it got past its own check
        a.hello_extra = lambda: {'role': 'node', 'name': 'alice', 'port': a.port, 'v': __version__, 'rel': '99.0'}
        bdir = fake_install(self.tmp, 'bob-install')
        b = self.mk('bob', bdir)
        b.add_buddy('127.0.0.1:%d' % a.port)
        self.assertTrue(wait(lambda: a.id in b.links))
        time.sleep(1.5)
        self.assertEqual(b.rec.kinds('update'), [])
        self.assertEqual(open(os.path.join(bdir, 'pikes.py')).read(), '# old\n')

    def test_room_hands_out_updates(self):
        m, blob = make_release('99.0')
        rel = os.path.join(self.tmp, 'rel')
        os.makedirs(rel)
        open(os.path.join(rel, m['file']), 'wb').write(blob)
        json.dump(m, open(os.path.join(rel, 'manifest.json'), 'w'))
        self.room = Room(os.path.join(self.tmp, 'room'), 'R', host='127.0.0.1', port=0, log=lambda s: None)
        self.room.updates = rel
        self.room.start()
        bdir = fake_install(self.tmp, 'bob-install')
        b = self.mk('bob', bdir)
        b.add_room('127.0.0.1:%d#%s' % (self.room.port, self.room.id))
        self.assertTrue(wait(lambda: any(e['state'] == 'ready' for e in b.rec.kinds('update')), 15))
        self.assertEqual(b.updater.have['version'], '99.0')


class TestService(unittest.TestCase):
    def test_single_instance(self):
        tmp = tempfile.mkdtemp(prefix='pikes-inst-')
        try:
            got = []
            self.assertFalse(service.poke(tmp))
            inst = service.Instance(tmp, got.append)
            self.assertTrue(service.poke(tmp, 'show'))
            self.assertTrue(wait(lambda: got == ['show']))
            d = json.load(open(os.path.join(tmp, 'instance.json')))
            d['token'] = 'wrong'
            json.dump(d, open(os.path.join(tmp, 'instance.json'), 'w'))
            self.assertFalse(service.poke(tmp))
            inst.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'linux autostart')
    def test_autostart_entry(self):
        tmp = tempfile.mkdtemp(prefix='pikes-xdg-')
        old = os.environ.get('XDG_CONFIG_HOME')
        os.environ['XDG_CONFIG_HOME'] = tmp
        try:
            self.assertFalse(service.installed())
            p = service.install('/some where/prof')
            body = open(p).read()
            self.assertIn('--background', body)
            self.assertIn('"/some where/prof"', body)
            self.assertTrue(service.installed())
            self.assertTrue(service.uninstall())
            self.assertFalse(service.installed())
        finally:
            if old is None:
                os.environ.pop('XDG_CONFIG_HOME')
            else:
                os.environ['XDG_CONFIG_HOME'] = old
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == '__main__':
    unittest.main()
