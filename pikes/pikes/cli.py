"""Pikes in a terminal. Type /help."""
import os
import shlex
import sys
import threading
import time

from .node import Node

HELP = """\
  /id                       your Pike ID (give it to people)
  /add <id|host:port> [nickname]   add a buddy
  /del <who>                remove a buddy
  /list                     buddy list
  /to <who>                 talk to someone; then just type
  /msg <who> <text>         send one message
  /nudge [who]              buzz them
  /call [who]  /answer  /hangup  /mute      (who can be a group: group calls)
  /group new <name> <who> [who...]          make a group chat
  /group add <group> <who>   /group rename <group> <name>   /group leave <group>
  /status online|away|busy|invisible [message]
  /name <your name>
  /rooms                    your Pikes Rooms
  /room add <host:port[#ID]> [password]    /room del <host:port>
  /join <#channel> [room]   /part <#channel>   /say <#channel> <text>
  /who [room]               who's listed in a Room
  /history [who]
  /quit
"""


class CLI:
    def __init__(self, node):
        self.n = node
        self.cur = None
        self.ring = None
        self.lock = threading.Lock()
        node.listen(self.on_event)

    def out(self, s):
        with self.lock:
            sys.stdout.write('\r\x1b[K' + s + '\n' + self.prompt())
            sys.stdout.flush()

    def prompt(self):
        return '[%s]> ' % (self.n.display_name(self.cur) if self.cur else 'pikes')

    def who(self, s):
        if not s:
            return self.cur
        rows = self.n.buddy_rows()
        s2 = s.upper().replace('-', '')
        for r in rows:
            if r['id'].replace('-', '') == s2 or r['name'].lower() == s.lower():
                return r['id']
        for r in rows:
            if r['id'].replace('-', '').startswith(s2) or r['name'].lower().startswith(s.lower()):
                return r['id']
        from .ids import norm_id
        return norm_id(s)

    def on_event(self, kind, ev):
        n = self.n
        if kind == 'msg':
            e = ev['entry']
            if e['dir'] == 'in':
                who = n.display_name(ev['id'])
                if e.get('from'):
                    who = '%s @ %s' % (n.display_name(e['from']), who)
                self.out('\x1b[1;31m%s\x1b[0m: %s' % (who, e['text']))
                if not self.cur:
                    self.cur = ev['id']
            elif e['dir'] == 'sys':
                self.out('\x1b[2m* %s\x1b[0m' % e['text'])
        elif kind == 'msg-state' and ev['state'] in ('mailed', 'pending'):
            self.out('\x1b[2m(%s %s)\x1b[0m' % ('left with a Room for' if ev['state'] == 'mailed' else 'waiting for',
                                                n.display_name(ev['id'])))
        elif kind == 'call':
            if ev['state'] == 'ringing' and self.ring != ev['cid']:
                self.ring = ev['cid']
                if ev.get('group'):
                    self.out('\x1b[1;32m*** %s started a group call in %s! /answer or /hangup\x1b[0m' % (
                        n.display_name(ev['by']), n.display_name(ev['id'])))
                else:
                    self.out('\x1b[1;32m*** %s is calling! /answer or /hangup\x1b[0m' % n.display_name(ev['id']))
            elif ev['state'] == 'ended':
                self.ring = None
            elif ev['state'] == 'active' and ev.get('error'):
                self.out('audio problem: %s' % ev['error'])
        elif kind == 'nudge':
            self.out('\x07\x1b[1;33m*** %s nudged you!\x1b[0m' % n.display_name(ev['id']))
        elif kind == 'chan':
            m = ev['m']
            if m.get('kind') == 'say':
                self.out('\x1b[36m%s\x1b[0m <%s> %s' % (m['ch'], m.get('name') or m['from'], m['text']))
            elif not m.get('backlog'):
                self.out('\x1b[2m%s: %s %s\x1b[0m' % (m['ch'], m.get('name'), 'joined' if m['kind'] == 'join' else 'left'))
        elif kind == 'room':
            for r in n.room_rows():
                if r['addr'] == ev['addr'] and r['state'] in ('online', 'refused', 'error'):
                    self.out('\x1b[2m[Room %s: %s%s]\x1b[0m' % (r['name'], r['state'], (' - ' + r['error']) if r['error'] else ''))
        elif kind == 'log':
            self.out('\x1b[2m%s\x1b[0m' % ev['text'])

    def run(self):
        print('Pikes %s - you are %s, Pike ID %s. /help for commands.' % (
            __import__('pikes').__version__, self.n.name, self.n.id))
        while True:
            try:
                line = input(self.prompt())
            except (EOFError, KeyboardInterrupt):
                break
            try:
                if self.handle(line.strip()) is False:
                    break
            except ValueError as e:
                print('  %s' % e)
            except Exception as e:
                print('  error: %r' % e)
        self.n.stop()

    def handle(self, line):
        n = self.n
        if not line:
            return
        if not line.startswith('/'):
            if not self.cur:
                print('  Pick someone first: /to <name>')
                return
            n.send_text(self.cur, line)
            return
        parts = line.split(None, 1)
        cmd, rest = parts[0].lower(), (parts[1] if len(parts) > 1 else '')
        args = shlex.split(rest) if rest else []
        if cmd in ('/quit', '/exit', '/q'):
            return False
        if cmd == '/help':
            print(HELP)
        elif cmd == '/id':
            print('  %s  (%s)  port %d' % (n.id, n.name, n.port))
            for a in n.my_addrs():
                print('    reachable at %s' % a)
        elif cmd == '/add':
            pid = n.add_buddy(args[0], ' '.join(args[1:]))
            print('  added %s' % pid)
        elif cmd == '/del':
            n.remove_buddy(self.who(rest))
        elif cmd in ('/list', '/buddies', '/ls'):
            g = None
            for r in n.buddy_rows():
                if r['group'] != g:
                    g = r['group']
                    print('  -- %s' % g)
                dot = {'online': '\x1b[32m●', 'away': '\x1b[33m●', 'busy': '\x1b[31m●'}.get(r['status'], '\x1b[2m○')
                print('   %s\x1b[0m %-20s %s %s%s' % (dot, r['name'][:20], r['id'], r['status'],
                                                     (' "%s"' % r['msg']) if r['msg'] else ''))
        elif cmd == '/to':
            self.cur = self.who(rest)
        elif cmd == '/msg':
            who, _, text = rest.partition(' ')
            n.send_text(self.who(who), text)
        elif cmd == '/nudge':
            if not n.nudge(self.who(rest)):
                print('  They need to be online to get a nudge.')
        elif cmd == '/call':
            who = self.who(rest)
            c = n.call(who)
            print('  calling %s... /hangup to stop' % n.display_name(who))
        elif cmd == '/answer':
            if self.ring:
                n.answer(self.ring)
        elif cmd == '/hangup':
            c = n.active_call()
            if c:
                (n.decline if c.state == 'ringing' else n.hangup)(c.cid)
        elif cmd == '/mute':
            c = n.active_call()
            if c:
                n.mute(c.cid)
                print('  muted' if c.audio and c.audio.muted else '  unmuted')
        elif cmd == '/group':
            sub = args[0] if args else ''
            if sub == 'new' and len(args) >= 3:
                key = n.create_group(args[1], [self.who(w) for w in args[2:]])
                self.cur = key
                print('  made %s; you are talking to it now' % n.display_name(key))
            elif sub in ('add', 'rename', 'leave') and len(args) >= 2:
                key = self.who(args[1])
                if not n.group(key or ''):
                    raise ValueError('no group called %s' % args[1])
                if sub == 'add':
                    n.add_to_group(key, [self.who(w) for w in args[2:]])
                elif sub == 'rename':
                    n.rename_group(key, ' '.join(args[2:]))
                else:
                    n.leave_group(key)
                    if self.cur == key:
                        self.cur = None
            else:
                print('  /group new <name> <who> [who...] | add <group> <who> | rename <group> <name> | leave <group>')
        elif cmd == '/status':
            n.set_status(args[0], ' '.join(args[1:]) if len(args) > 1 else None)
        elif cmd == '/name':
            n.set_status(name=rest)
        elif cmd == '/rooms':
            for r in n.room_rows():
                print('  %-24s %-10s %s %s' % (r['addr'], r['state'], r['name'], r['error']))
        elif cmd == '/room':
            if args[0] == 'add':
                n.add_room(args[1], args[2] if len(args) > 2 else '')
            elif args[0] == 'del':
                n.remove_room(args[1])
        elif cmd in ('/join', '/part', '/say', '/who'):
            rooms = [r for r in n.rooms.values() if r.online]
            if not rooms:
                print('  No Room is connected.')
                return
            room = rooms[0]
            if cmd == '/join':
                room.join(args[0] if args[0].startswith('#') else '#' + args[0])
            elif cmd == '/part':
                room.part(args[0])
            elif cmd == '/say':
                room.say(args[0], ' '.join(args[1:]))
            else:
                room.send({'t': 'who'})
                time.sleep(0.5)
                for u in room.who_list:
                    print('  %s %s %s' % (u['id'], u['name'], u['status']))
        elif cmd == '/history':
            for e in n.history(self.who(rest), 30):
                print('  %s %s %s%s' % (time.strftime('%H:%M', time.localtime(e['ts'])),
                                        {'in': '<', 'out': '>', 'sys': '*'}[e['dir']],
                                        (n.display_name(e['from']) + ': ') if e.get('from') and e['dir'] == 'in' else '',
                                        e['text']))
        else:
            print('  unknown command; /help')


def main(argv):
    import argparse
    ap = argparse.ArgumentParser(prog='pikes --cli')
    ap.add_argument('--profile', default=os.environ.get('PIKES_HOME', '~/.pikes'))
    ap.add_argument('--name')
    ap.add_argument('--port', type=int)
    a, _ = ap.parse_known_args(argv)
    from . import service
    node = Node(a.profile, a.name, a.port).start()
    try:
        inst = service.Instance(a.profile, lambda cmd: None)    # so a second copy knows we're here
    except OSError:
        inst = None
    try:
        CLI(node).run()
    finally:
        if inst:
            inst.close()
