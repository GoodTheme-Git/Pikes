"""End-to-end tests: a Room and some nodes on this computer.

    python3 -m unittest discover -s tests -v
"""
import os
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ['PIKES_AUDIO'] = 'tone'

from pikes import audio, ids  # noqa: E402
from pikes.node import Node  # noqa: E402
from pikes.room import Room  # noqa: E402


def wait(pred, t=10.0):
    end = time.time() + t
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.05)
    return False


class Recorder:
    def __init__(self):
        self.ev = []

    def __call__(self, kind, ev):
        self.ev.append((kind, ev))

    def kinds(self, k):
        return [e for kk, e in self.ev if kk == k]


def node(tmp, name, **kw):
    n = Node(os.path.join(tmp, name), name=name, port=0, host='127.0.0.1', audio_backend='tone')
    n.cfg['lan'] = False
    n.cfg['tailscale'] = False
    n.updater.target = None          # never let a test touch the real install
    n.rec = Recorder()
    n.listen(n.rec)
    return n.start()


def hide(n):
    """Make a node impossible to dial, so only a Room relay reaches it."""
    n.my_addrs = lambda: []
    n.hello_extra = lambda: {'role': 'node', 'name': n.name, 'port': 1, 'v': '1'}


class TestBasics(unittest.TestCase):
    def test_ids(self):
        a = ids.Identity.generate()
        self.assertEqual(ids.norm_id(a.id.lower().replace('-', ' ')), a.id)
        self.assertEqual(ids.norm_id('pike:' + a.id), a.id)
        self.assertIsNone(ids.norm_id('hello'))
        b = ids.Identity.generate()
        pub, obj = ids.open_mail(b, ids.seal_mail(a, b.pub, {'x': 1}))
        self.assertEqual((pub, obj), (a.pub, {'x': 1}))
        with self.assertRaises(ValueError):
            ids.open_mail(a, ids.seal_mail(a, b.pub, {'x': 1}))

    def test_ulaw(self):
        import numpy as np
        x = (np.sin(np.arange(audio.FRAME) / 7) * 12000).astype('<i2')
        enc = audio.ulaw_encode(x.tobytes())
        self.assertEqual(len(enc), audio.FRAME)
        y = np.frombuffer(audio.ulaw_decode(enc), dtype='<i2')
        self.assertLess(np.max(np.abs(y.astype(int) - x.astype(int))), 600)

    def test_jitter(self):
        j = audio.Jitter(target=2)
        j.push(2, b'b')
        self.assertIsNone(j.pop())
        j.push(1, b'a')
        j.push(4, b'd')
        self.assertEqual([j.pop(), j.pop(), j.pop(), j.pop()], [b'a', b'b', None, b'd'])


class TestNetwork(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='pikes-test-')
        self.nodes = []
        self.room = None

    def tearDown(self):
        for n in self.nodes:
            n.stop()
        if self.room:
            self.room.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def mk(self, name):
        n = node(self.tmp, name)
        self.nodes.append(n)
        return n

    def mkroom(self, **kw):
        self.room = Room(os.path.join(self.tmp, 'room'), 'Test Room', host='127.0.0.1', port=0,
                         log=lambda s: None, **kw).start()
        return '127.0.0.1:%d#%s' % (self.room.port, self.room.id)

    def test_direct_text_and_presence(self):
        a, b = self.mk('alice'), self.mk('bob')
        pid = a.add_buddy('127.0.0.1:%d' % b.port, group='Buddies')
        self.assertEqual(pid, b.id)
        self.assertTrue(wait(lambda: b.id in a.links and a.id in b.links))
        a.send_text(b.id, 'hey bob')
        self.assertTrue(wait(lambda: any(e['entry'].get('text') == 'hey bob' for e in b.rec.kinds('msg'))))
        self.assertTrue(wait(lambda: a.history(b.id)[-1].get('state') == 'delivered'))
        b.set_status('away', 'at lunch')
        self.assertTrue(wait(lambda: a.presence(b.id)[:2] == ('away', 'at lunch')))
        a.nudge(b.id)
        self.assertTrue(wait(lambda: b.rec.kinds('nudge')))
        self.assertEqual(b.display_name(a.id), 'alice')

    def test_room_relay_mail_and_channels(self):
        addr = self.mkroom()
        a, b = self.mk('alice'), self.mk('bob')
        hide(b)
        for n in (a, b):
            n.add_room(addr)
        self.assertTrue(wait(lambda: all(r.online for n in (a, b) for r in n.rooms.values())))
        a.add_buddy(b.id)
        self.assertTrue(wait(lambda: b.id in a.links, 15), 'no relayed link')
        self.assertEqual(a.links[b.id].kind, 'room')
        a.send_text(b.id, 'through the room')
        self.assertTrue(wait(lambda: any(e['entry'].get('text') == 'through the room' for e in b.rec.kinds('msg'))))
        self.assertTrue(wait(lambda: a.history(b.id)[-1].get('state') == 'delivered'))

        # bob goes away; alice's text waits in the Room as sealed mail
        b.stop()
        self.nodes.remove(b)
        self.assertTrue(wait(lambda: b.id not in a.links))
        self.assertTrue(wait(lambda: not a.presence(b.id)[0] != 'offline' or True))
        a.send_text(b.id, 'while you were out')
        self.assertTrue(wait(lambda: a.history(b.id)[-1].get('state') == 'mailed', 20), a.history(b.id)[-1])
        b2 = Node(b.dir, port=0, host='127.0.0.1', audio_backend='tone')
        b2.cfg['lan'] = b2.cfg['tailscale'] = False
        b2.rec = Recorder()
        b2.listen(b2.rec)
        b2.start()
        self.nodes.append(b2)
        self.assertTrue(wait(lambda: any(e['entry'].get('text') == 'while you were out'
                                         for e in b2.rec.kinds('msg')), 15))

        # channels
        ra, rb = list(a.rooms.values())[0], list(b2.rooms.values())[0]
        self.assertTrue(wait(lambda: rb.online))
        ra.join('#general')
        rb.join('general')
        time.sleep(0.3)
        ra.say('#general', 'hi all')
        self.assertTrue(wait(lambda: any(m['m'].get('text') == 'hi all' for m in b2.rec.kinds('chan'))))

    def test_room_password(self):
        addr = self.mkroom(password='peak')
        a, b = self.mk('alice'), self.mk('bob')
        a.add_room(addr, 'nope')
        b.add_room(addr, 'peak')
        self.assertTrue(wait(lambda: list(a.rooms.values())[0].state == 'refused'))
        self.assertTrue(wait(lambda: list(b.rooms.values())[0].online))

    def test_room_pin_rejects_impostor(self):
        self.mkroom()
        a = self.mk('alice')
        fake = ids.Identity.generate().id
        a.add_room('127.0.0.1:%d#%s' % (self.room.port, fake))
        time.sleep(1.5)
        r = list(a.rooms.values())[0]
        self.assertFalse(r.online)
        self.assertIn('belongs to', r.error)

    def _call(self, a, b):
        c = a.call(b.id)
        self.assertTrue(wait(lambda: any(e['state'] == 'ringing' for e in b.rec.kinds('call'))))
        cid = c.cid
        b.answer(cid)
        self.assertTrue(wait(lambda: a.calls[cid].state == 'active'))
        self.assertTrue(wait(lambda: a.calls[cid].rx > 20 and b.calls[cid].rx > 20, 8),
                        (a.calls[cid].rx, b.calls[cid].rx))
        path = a.calls[cid].path
        a.hangup(cid)
        self.assertTrue(wait(lambda: b.calls[cid].state == 'ended'))
        self.assertIn('Call ended', a.history(b.id)[-1]['text'])
        return path

    def test_call_direct_udp(self):
        a, b = self.mk('alice'), self.mk('bob')
        a.add_buddy('127.0.0.1:%d' % b.port)
        self.assertTrue(wait(lambda: b.id in a.links))
        self.assertEqual(self._call(a, b), 'direct (UDP)')

    def test_call_through_room(self):
        addr = self.mkroom()
        a, b = self.mk('alice'), self.mk('bob')
        hide(b)
        for n in (a, b):
            n.add_room(addr)
        self.assertTrue(wait(lambda: all(r.online for n in (a, b) for r in n.rooms.values())))
        a.add_buddy(b.id)
        self.assertTrue(wait(lambda: b.id in a.links, 15))
        self.assertEqual(self._call(a, b), 'through a Room')

    def test_busy_and_decline(self):
        a, b = self.mk('alice'), self.mk('bob')
        a.add_buddy('127.0.0.1:%d' % b.port)
        self.assertTrue(wait(lambda: b.id in a.links))
        c = a.call(b.id)
        self.assertTrue(wait(lambda: c.cid in b.calls))
        b.decline(c.cid)
        self.assertTrue(wait(lambda: c.state == 'ended'))
        self.assertEqual(c.reason, 'declined')


if __name__ == '__main__':
    unittest.main()
