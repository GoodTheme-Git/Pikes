"""Group chats and group calls."""
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pikes.room import Room  # noqa: E402
from test_pikes import node, wait  # noqa: E402


class TestGroups(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='pikes-grp-')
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

    def trio(self):
        """alice is buddies with bob and carol; bob and carol don't know each other."""
        a, b, c = self.mk('alice'), self.mk('bob'), self.mk('carol')
        a.add_buddy('127.0.0.1:%d' % b.port)
        a.add_buddy('127.0.0.1:%d' % c.port)
        self.assertTrue(wait(lambda: b.id in a.links and c.id in a.links))
        return a, b, c

    @staticmethod
    def texts(n, key):
        return [(e.get('from'), e['text']) for e in n.history(key) if e['dir'] != 'sys']

    def test_group_text(self):
        a, b, c = self.trio()
        key = a.create_group('Peak Crew', [b.id, c.id])
        a.send_text(key, 'hi all')
        for n in (b, c):
            self.assertTrue(wait(lambda: ('%s' % a.id, 'hi all') in self.texts(n, key)), n.name)
            self.assertEqual(n.display_name(key), 'Peak Crew')
            self.assertEqual(sorted(n.group(key)['members']), sorted([a.id, b.id, c.id]))
        self.assertTrue(wait(lambda: a.history(key)[-1].get('state') == 'delivered'))
        # bob reaches carol with no buddy entry, using what alice told him
        b.send_text(key, 'hey carol')
        self.assertTrue(wait(lambda: (b.id, 'hey carol') in self.texts(c, key), 15))
        self.assertTrue(wait(lambda: (b.id, 'hey carol') in self.texts(a, key)))
        # rename and add/leave travel too
        c.rename_group(key, 'Summit')
        self.assertTrue(wait(lambda: a.display_name(key) == 'Summit' and b.display_name(key) == 'Summit'))
        b.leave_group(key)
        self.assertTrue(wait(lambda: b.id not in a.group(key)['members'] and b.id not in c.group(key)['members']))
        self.assertIsNone(b.group(key))
        rows = [r for r in a.buddy_rows() if r.get('is_group')]
        self.assertEqual([r['name'] for r in rows], ['Summit'])

    def test_group_text_to_offline_member_by_mail(self):
        self.room = Room(os.path.join(self.tmp, 'room'), 'R', host='127.0.0.1', port=0, log=lambda s: None).start()
        raddr = '127.0.0.1:%d#%s' % (self.room.port, self.room.id)
        a, b, c = self.trio()
        for n in (a, b, c):
            n.add_room(raddr)
        self.assertTrue(wait(lambda: all(r.online for n in (a, b, c) for r in n.rooms.values())))
        cprof = c.dir
        c.stop()
        self.nodes.remove(c)
        self.assertTrue(wait(lambda: c.id not in a.links))
        key = a.create_group('Crew', [b.id, c.id])
        a.send_text(key, 'while you were out')
        self.assertTrue(wait(lambda: a.history(key)[-1].get('state') == 'mailed', 20))
        c2 = node(self.tmp, os.path.basename(cprof))
        self.nodes.append(c2)
        self.assertTrue(wait(lambda: ('%s' % a.id, 'while you were out') in self.texts(c2, key), 20))
        self.assertEqual(c2.display_name(key), 'Crew')

    def test_group_call_mesh(self):
        a, b, c = self.trio()
        key = a.create_group('Crew', [b.id, c.id])
        self.assertTrue(wait(lambda: b.group(key) and c.group(key)))
        gc = a.call(key)
        for n in (b, c):
            self.assertTrue(wait(lambda: n.active_call() and n.active_call().state == 'ringing'), n.name)
        b.answer(b.active_call().cid)
        self.assertTrue(wait(lambda: a.active_call().state == 'active'))
        c.answer(c.active_call().cid)
        # everyone ends up with a live leg to both others
        for n in (a, b, c):
            self.assertTrue(wait(lambda: len(n.active_call().in_call()) == 2, 15),
                            '%s has %s' % (n.name, n.active_call().info()['people']))
        self.assertTrue(wait(lambda: all(l.rx > 20 for n in (a, b, c) for l in n.active_call().legs.values()), 15))
        self.assertEqual(gc.gcid, b.active_call().gcid)
        b.hangup(b.active_call().cid)
        self.assertTrue(wait(lambda: len(a.active_call().in_call()) == 1 and len(c.active_call().in_call()) == 1))
        self.assertIsNone(b.active_call())
        a.hangup(gc.gcid)
        self.assertTrue(wait(lambda: c.active_call() is None))
        self.assertTrue(any('Group call ended' in e['text'] for e in c.history(key)))

    def test_join_late(self):
        a, b, c = self.trio()
        key = a.create_group('Crew', [b.id, c.id])
        self.assertTrue(wait(lambda: b.group(key) and c.group(key)))
        a.call(key)
        self.assertTrue(wait(lambda: b.active_call() and c.active_call()))
        b.answer(b.active_call().cid)
        c.decline(c.active_call().cid)
        self.assertTrue(wait(lambda: c.active_call() is None))
        self.assertTrue(wait(lambda: c.gcall_seen.get(key[2:], {}).get('ids')))
        self.assertTrue(any(r['call_live'] for r in c.buddy_rows() if r.get('is_group')))
        c.call(key)                                   # joins the call that's going on
        for n in (a, b, c):
            self.assertTrue(wait(lambda: n.active_call() and len(n.active_call().in_call()) == 2, 15), n.name)

    def test_one_to_one_still_busy_during_group_call(self):
        a, b, c = self.trio()
        key = a.create_group('Crew', [b.id])
        self.assertTrue(wait(lambda: b.group(key)))
        a.call(key)
        self.assertTrue(wait(lambda: b.active_call()))
        b.answer(b.active_call().cid)
        self.assertTrue(wait(lambda: a.active_call().state == 'active'))
        cc = c.call(a.id)
        self.assertTrue(wait(lambda: cc.state == 'ended'))
        self.assertEqual(cc.reason, 'busy')


if __name__ == '__main__':
    unittest.main()
