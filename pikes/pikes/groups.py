"""Group chats and group calls. Still no server.

A group is a random ID, a name, and a member list that every member keeps a
copy of. A group text is sent to each member separately over the usual
encrypted links (or sealed mail if they're offline), so nothing new has to be
trusted. Anyone in a group can rename it or add people; the newest change wins.

A group call is a mesh: everyone in the call has an ordinary two-person call
"leg" with everyone else, all sharing one microphone and one mixed speaker.
Whoever joins gets the list of people already in the call and calls each of
them; those legs are answered automatically.

Group keys look like 'G-<16 hex>' and work wherever a Pike ID does:
send_text, history, display_name, presence, call. Link messages:

    gmsg  {gid, mid, text, ts, name, gname, members, gv}   -> gack {gid, mid}
    ginfo {gid, name, members, gv, hints}                  rename / add / leave
    call  {... gid, gcid, gname, members}                  a group call leg
    gcall-roster {gcid, ids}       people already in the call (join them)
    gcall-state  {gid, gcid, ids}  who's in a group's call (for "Join")
"""
import os
import re
import threading
import time

from . import audio
from .ids import b64, norm_id, seal_mail

GID_RE = re.compile(r'^[0-9a-f]{16}$')
MAX_MEMBERS = 50
MAX_CALL = 8          # people in one group call (each one costs ~128 kbit/s each way)


def gkey(gid):
    return 'G-' + gid


def is_group(key):
    return isinstance(key, str) and key.startswith('G-') and bool(GID_RE.match(key[2:]))


def _now():
    return time.time()


class GroupCall:
    def __init__(self, node, gcid, gid, by):
        self.node, self.gcid, self.gid, self.by = node, gcid, gid, by
        self.legs = {}             # pid -> Call
        self.dialing = set()
        self.state = 'calling'     # calling (we started/joined, nobody yet), ringing, active, ended
        self.reason = ''
        self.t0 = _now()
        self.started = None
        self.audio = None
        self.muted = False

    @property
    def key(self):
        return gkey(self.gid)

    @property
    def cid(self):
        return self.gcid

    @property
    def pid(self):          # so code written for two-person calls can show a name
        return self.key

    @property
    def path(self):
        live = self.in_call()
        return 'group call, %d other%s' % (len(live), '' if len(live) == 1 else 's')

    @property
    def duration(self):
        return (_now() - self.started) if self.started else 0

    def in_call(self):
        return [p for p, c in self.legs.items() if c.state == 'active']

    def send_frame(self, enc):
        for c in list(self.legs.values()):
            if c.state == 'active':
                c.send_frame(enc)

    def info(self):
        a = self.audio
        n = self.node
        people = [{'id': p, 'name': n.display_name(p), 'state': c.state} for p, c in self.legs.items()
                  if c.state != 'ended']
        live = self.in_call()
        return {'cid': self.gcid, 'id': self.key, 'group': True, 'state': self.state,
                'outgoing': self.by == n.id, 'reason': self.reason, 'duration': self.duration,
                'path': self.path,
                'people': people, 'by': self.by,
                'muted': bool(a and a.muted), 'mic': a.mic_level if a else 0, 'spk': a.spk_level if a else 0,
                'error': a.error if a else '', 'lost': 0}


class GroupsMixin:
    """Mixed into Node. Expects Node's links, lock, history, emit, connect..."""

    def _groups_init(self):
        self.groups_path = os.path.join(self.dir, 'groups.json')
        self.groups = self._load(self.groups_path, {})
        self.goutbox_path = os.path.join(self.dir, 'goutbox.json')
        self.goutbox = self._load(self.goutbox_path, {})     # pid -> [[gid, mid], ...]
        self.gcalls = {}
        self.gcall_seen = {}                                 # gid -> {gcid, ids, ts}

    def save_groups(self):
        self._save(self.groups_path, self.groups)

    def save_goutbox(self):
        self._save(self.goutbox_path, self.goutbox)

    # -- managing groups -----------------------------------------------------------------
    def group(self, key):
        return self.groups.get(key[2:]) if is_group(key) else None

    def create_group(self, name, members):
        ids = []
        for m in members:
            pid = norm_id(m)
            if pid and pid != self.id and pid not in ids:
                ids.append(pid)
        if not ids:
            raise ValueError('Pick at least one buddy for the group.')
        gid = os.urandom(8).hex()
        g = {'name': (name or '').strip()[:60] or self._default_gname(ids), 'members': [self.id] + ids,
             'gv': int(_now() * 1000), 'by': self.id, 'created': _now()}
        with self.lock:
            self.groups[gid] = g
            self.save_groups()
        self.note(gkey(gid), 'You made the group "%s".' % g['name'])
        self._push_ginfo(gid)
        self.emit('buddies')
        return gkey(gid)

    def _default_gname(self, ids):
        names = [self.display_name(p) for p in ids[:3]]
        return ', '.join([self.name] + names) + ('...' if len(ids) > 3 else '')

    def rename_group(self, key, name):
        g = self.group(key)
        if not g or not name.strip():
            return
        g['name'] = name.strip()[:60]
        self._bump(g)
        self.note(key, 'You renamed the group to "%s".' % g['name'])
        self._push_ginfo(key[2:])

    def add_to_group(self, key, who):
        g = self.group(key)
        if not g:
            return
        added = []
        for w in who:
            pid = norm_id(w)
            if pid and pid not in g['members'] and len(g['members']) < MAX_MEMBERS:
                g['members'].append(pid)
                added.append(pid)
        if added:
            self._bump(g)
            self.note(key, 'You added %s.' % ', '.join(self.display_name(p) for p in added))
            self._push_ginfo(key[2:])

    def leave_group(self, key):
        g = self.group(key)
        if not g:
            return
        gid = key[2:]
        others = [p for p in g['members'] if p != self.id]
        g['members'] = others
        self._bump(g)
        self._push_ginfo(gid, to=others)
        with self.lock:
            self.groups.pop(gid, None)
            self.save_groups()
            for pid in list(self.goutbox):
                self.goutbox[pid] = [x for x in self.goutbox[pid] if x[0] != gid]
                if not self.goutbox[pid]:
                    del self.goutbox[pid]
            self.save_goutbox()
        self.emit('buddies')

    def _bump(self, g):
        g['gv'] = max(int(_now() * 1000), g.get('gv', 0) + 1)
        g['by'] = self.id
        with self.lock:
            self.save_groups()
        self.emit('buddies')

    def _hints(self, g):
        out = {}
        for p in g['members']:
            if p == self.id:
                continue
            h = {'name': self.display_name(p)}
            pub = self.pub_of(p)
            if pub:
                h['pub'] = b64(pub)
            b = self.buddies.get(p) or {}
            addrs = ([b['last_addr']] if b.get('last_addr') else []) + list(b.get('addrs') or [])
            if addrs:
                h['addrs'] = addrs[:4]
            out[p] = h
        out[self.id] = {'name': self.name, 'pub': b64(self.ident.pub)}
        return out

    def _ginfo_msg(self, gid, g):
        return {'t': 'ginfo', 'gid': gid, 'name': g['name'], 'members': g['members'], 'gv': g['gv'],
                'hints': self._hints(g)}

    def _push_ginfo(self, gid, to=None):
        """Tell members about a change: live if connected, sealed mail otherwise."""
        g = self.groups.get(gid)
        if not g:
            return
        m = self._ginfo_msg(gid, g)
        for pid in to or g['members']:
            if pid == self.id:
                continue
            l = self.links.get(pid)
            if l and not l.closed:
                l.send(m)
            else:
                threading.Thread(target=self._ginfo_later, args=(pid, m), daemon=True).start()

    def _ginfo_later(self, pid, m):
        if self.connect(pid, wait=True) and pid in self.links:
            self.links[pid].send(m)
            return
        self._mail_obj(pid, m)

    def _mail_obj(self, pid, obj):
        pub = self.pub_of(pid)
        if not pub:
            return False
        blob = b64(seal_mail(self.ident, pub, obj))
        ok = False
        for r in list(self.rooms.values()):
            if r.online:
                ok = r.send({'t': 'mail', 'to': pid, 'd': blob}) or ok
        return ok

    def _learn_hints(self, hints):
        if not isinstance(hints, dict):
            return
        for p, h in list(hints.items())[:MAX_MEMBERS + 1]:
            pid = norm_id(p)
            if not pid or pid == self.id or not isinstance(h, dict):
                continue
            if h.get('pub'):
                self._learn_pub(pid, h['pub'])
            with self.lock:
                peer = self.peers.setdefault(pid, {})
                if h.get('name') and not peer.get('name'):
                    peer['name'] = str(h['name'])[:60]
                if isinstance(h.get('addrs'), list):
                    peer['addrs'] = [str(a)[:80] for a in h['addrs'][:4]]

    def _apply_ginfo(self, frm, m, quiet=False):
        """A group's details from a member. Returns the group (or None if refused)."""
        gid = str(m.get('gid', ''))
        if not GID_RE.match(gid):
            return None
        members = [p for p in (norm_id(x) for x in (m.get('members') or [])[:MAX_MEMBERS]) if p]
        try:
            gv = int(m.get('gv', 0))
        except (TypeError, ValueError):
            gv = 0
        name = str(m.get('name') or 'Group')[:60]
        with self.lock:
            g = self.groups.get(gid)
            if g is None:
                if self.id not in members or frm not in members:
                    return None
                g = {'name': name, 'members': members, 'gv': gv, 'by': frm, 'created': _now()}
                self.groups[gid] = g
                self.save_groups()
                new = True
            else:
                new = False
                if frm not in g['members'] or gv <= g.get('gv', 0):
                    return g
                old_name, old_members = g['name'], list(g['members'])
                g.update({'name': name, 'members': members, 'gv': gv, 'by': frm})
                if self.id not in members:
                    del self.groups[gid]
                self.save_groups()
        self._learn_hints(m.get('hints'))
        if new:
            self.note(gkey(gid), '%s added you to "%s".' % (self.display_name(frm), name))
        elif not quiet:
            who = self.display_name(frm)
            if self.id not in members:
                self.note(gkey(gid), '%s removed you from the group.' % who)
            if name != old_name:
                self.note(gkey(gid), '%s renamed the group to "%s".' % (who, name))
            joined = [p for p in members if p not in old_members]
            left = [p for p in old_members if p not in members and p != self.id]
            if joined:
                self.note(gkey(gid), '%s added %s.' % (who, ', '.join(self.display_name(p) for p in joined)))
            for p in left:
                self.note(gkey(gid), '%s left the group.' % self.display_name(p) if p == frm
                          else '%s removed %s.' % (who, self.display_name(p)))
        self.emit('buddies')
        return self.groups.get(gid)

    # -- group texts -------------------------------------------------------------------------
    def _send_group(self, key, text):
        g = self.group(key)
        if not g:
            return None
        gid = key[2:]
        e = {'mid': os.urandom(6).hex(), 'dir': 'out', 'text': text, 'ts': _now(), 'state': 'sending',
             'from': self.id}
        self._hist_add(key, e)
        self.emit('msg', id=key, entry=e)
        others = [p for p in g['members'] if p != self.id]
        with self.lock:
            for pid in others:
                self.goutbox.setdefault(pid, []).append([gid, e['mid']])
            self.save_goutbox()
        if not others:
            self._hist_state(key, e['mid'], 'delivered')
        for pid in others:
            if not self._gflush(pid):
                self.connect(pid)
        return e

    def _gmsg_wire(self, gid, g, e):
        return {'t': 'gmsg', 'gid': gid, 'mid': e['mid'], 'text': e['text'], 'ts': e['ts'], 'name': self.name,
                'gname': g['name'], 'members': g['members'], 'gv': g['gv']}

    def _gpending(self, pid):
        out = []
        for gid, mid in list(self.goutbox.get(pid) or []):
            g = self.groups.get(gid)
            if not g:
                continue
            for e in reversed(self.history(gkey(gid))):
                if e.get('mid') == mid:
                    out.append((gid, g, e))
                    break
        return out

    def _gflush(self, pid):
        l = self.links.get(pid)
        if not l or l.closed:
            return False
        for gid, g, e in self._gpending(pid):
            if l.send(self._gmsg_wire(gid, g, e)) and e.get('state') in ('sending', 'pending'):
                self._hist_state(gkey(gid), e['mid'], 'sent')
        return True

    def _gmail_outbox(self, pid):
        for gid, g, e in self._gpending(pid):
            if self._mail_obj(pid, self._gmsg_wire(gid, g, e)):
                self._gdone(pid, gid, e['mid'])
                if e.get('state') in ('sending', 'pending', 'sent'):
                    self._hist_state(gkey(gid), e['mid'], 'mailed')
            elif e.get('state') == 'sending':
                self._hist_state(gkey(gid), e['mid'], 'pending')

    def _gdone(self, pid, gid, mid):
        """pid has message mid; True if nobody is still waiting for it."""
        with self.lock:
            lst = self.goutbox.get(pid) or []
            if [gid, mid] in lst:
                lst.remove([gid, mid])
                if not lst:
                    self.goutbox.pop(pid, None)
                self.save_goutbox()
            return not any([gid, mid] in v for v in self.goutbox.values())

    def _got_gmsg(self, pid, m, link=None, via=''):
        gid, mid = str(m.get('gid', '')), str(m.get('mid', ''))[:40]
        if not GID_RE.match(gid):
            return
        g = self.groups.get(gid)
        info = dict(m, name=m.get('gname'))          # in a gmsg, 'name' is the sender's name
        if g is None or pid not in g['members']:
            g = self._apply_ginfo(pid, info, quiet=True)
            if not g or pid not in g['members']:
                return
        elif m.get('gv', 0) > g.get('gv', 0):
            self._apply_ginfo(pid, info)
        if link:
            link.send({'t': 'gack', 'gid': gid, 'mid': mid})
        key = gkey(gid)
        with self.lock:
            if (key, mid) in self.seen:
                return
            self.seen[(key, mid)] = 1
            for e in self.history(key)[-500:]:
                if e.get('mid') == mid and e.get('from') == pid:
                    return
        if m.get('name'):
            with self.lock:
                p = self.peers.setdefault(pid, {})
                if not p.get('name'):
                    p['name'] = str(m['name'])[:60]
        try:
            ts = float(m.get('ts', _now()))
        except (TypeError, ValueError):
            ts = _now()
        e = {'mid': mid, 'dir': 'in', 'from': pid, 'name': self.display_name(pid),
             'text': str(m.get('text', ''))[:4000], 'ts': ts, 'rx': _now()}
        if via:
            e['via'] = via
        self._hist_add(key, e)
        self.emit('msg', id=key, entry=e)

    def _group_json(self, link, m):
        """Link messages for groups. True if handled."""
        t, pid = m.get('t'), link.peer_id
        if t == 'gmsg':
            self._got_gmsg(pid, m, link)
        elif t == 'gack':
            gid, mid = str(m.get('gid', '')), str(m.get('mid', ''))
            if self._gdone(pid, gid, mid) and gid in self.groups:
                cur = next((e.get('state') for e in reversed(self.history(gkey(gid))) if e.get('mid') == mid), None)
                if cur != 'mailed':
                    self._hist_state(gkey(gid), mid, 'delivered')
        elif t == 'ginfo':
            self._apply_ginfo(pid, m)
        elif t == 'gcall-roster':
            self._gc_roster(pid, m)
        elif t == 'gcall-state':
            self._gc_state_in(pid, m)
        else:
            return False
        return True

    def _group_mail(self, pid, obj):
        if obj.get('t') == 'gmsg':
            self._got_gmsg(pid, obj, via='room mail')
        elif obj.get('t') == 'ginfo':
            self._apply_ginfo(pid, obj)

    def group_rows(self):
        rows = []
        for gid, g in self.groups.items():
            others = [p for p in g['members'] if p != self.id]
            on = [p for p in others if self.presence(p)[0] != 'offline']
            seen = self.gcall_seen.get(gid)
            live = gid in {c.gid for c in self.gcalls.values() if c.state != 'ended'} or \
                bool(seen and seen['ids'] and _now() - seen['ts'] < 3 * 3600)
            rows.append({'id': gkey(gid), 'name': g['name'], 'group': 'Group Chats',
                         'status': 'online' if on else 'offline',
                         'msg': ('call on · ' if live else '') + '%d of %d online' % (len(on), len(others)),
                         'via': '', 'buddy': False, 'is_group': True, 'members': g['members'], 'call_live': live})
        rows.sort(key=lambda r: r['name'].lower())
        return rows

    def group_presence(self, key):
        g = self.group(key)
        if not g:
            return 'offline', '', ''
        others = [p for p in g['members'] if p != self.id]
        on = [p for p in others if self.presence(p)[0] != 'offline']
        return ('online' if on else 'offline'), ', '.join(self.display_name(p) for p in others), ''

    # -- group calls ----------------------------------------------------------------------------
    def group_call(self, key):
        """Start a group call, or join the one already going on in this group."""
        g = self.group(key)
        if not g:
            raise ValueError('No such group.')
        gid = key[2:]
        for gc in self.gcalls.values():
            if gc.gid == gid and gc.state != 'ended':
                return gc
        if self.active_call():
            raise ValueError('You are already on a call.')
        seen = self.gcall_seen.get(gid)
        joining = seen and seen['ids'] and _now() - seen['ts'] < 3 * 3600
        gcid = seen['gcid'] if joining else os.urandom(8).hex()
        gc = GroupCall(self, gcid, gid, seen.get('by', '') if joining else self.id)
        self.gcalls[gcid] = gc
        self._gc_media(gc)
        targets = [p for p in (seen['ids'] if joining else g['members']) if p != self.id]
        if not joining:
            self.note(key, 'You started a group call.')
        for pid in targets[:MAX_CALL - 1]:
            threading.Thread(target=self._gc_dial, args=(gc, pid), daemon=True).start()
        self._gc_event(gc)
        return gc

    def _gc_media(self, gc):
        if not gc.audio:
            gc.audio = audio.AudioSession(gc.send_frame, self.audio_backend)
            gc.audio.start()

    def _gc_dial(self, gc, pid):
        with self.lock:
            if gc.state == 'ended' or pid in gc.legs or pid in gc.dialing or pid == self.id:
                return
            gc.dialing.add(pid)
        try:
            self._gc_dial2(gc, pid)
        finally:
            gc.dialing.discard(pid)

    def _gc_dial2(self, gc, pid):
        if pid not in self.links and not self.connect(pid, wait=True):
            return
        link = self.links.get(pid)
        if not link or gc.state == 'ended' or pid in gc.legs:
            return
        from .node import Call
        c = Call(self, os.urandom(8).hex(), pid, True, os.urandom(32))
        c.link, c.gc = link, gc
        gc.legs[pid] = c
        self.calls[c.cid] = c
        g = self.groups.get(gc.gid) or {}
        link.send({'t': 'call', 'cid': c.cid, 'key': b64(c.key), 'codec': audio.CODEC, 'udp': self.port,
                   'gid': gc.gid, 'gcid': gc.gcid, 'by': gc.by, 'gname': g.get('name', ''),
                   'members': g.get('members', []), 'gv': g.get('gv', 0)})
        self._gc_event(gc)

    def _gc_incoming(self, link, m, c):
        """An incoming call leg that belongs to a group call. Returns True if handled."""
        gcid, gid, pid = str(m.get('gcid', '')), str(m.get('gid', '')), link.peer_id
        if not GID_RE.match(gcid) or not GID_RE.match(gid):
            return False
        g = self.groups.get(gid)
        if g is None or pid not in g['members']:
            g = self._apply_ginfo(pid, dict(m, name=m.get('gname')), quiet=True)
        if not g or pid not in g['members']:
            link.send({'t': 'call-no', 'cid': c.cid, 'reason': 'not in that group'})
            return True
        gc = self.gcalls.get(gcid)
        c.gc = None
        if gc and gc.state != 'ended':
            old = gc.legs.get(pid)
            if old and old.state != 'ended':
                # both dialled each other at once: keep the leg dialled by the smaller ID
                if old.outgoing and old.state == 'calling' and pid < self.id:
                    old.state = 'ended'
                    self.calls.pop(old.cid, None)
                else:
                    link.send({'t': 'call-no', 'cid': c.cid, 'reason': 'dup'})
                    return True
            c.gc = gc
            gc.legs[pid] = c
            self.calls[c.cid] = c
            if gc.state in ('active', 'calling'):
                link.send({'t': 'call-ok', 'cid': c.cid, 'udp': self.port})
                self._leg_active(c)
                others = [p for p in gc.in_call() if p != pid]
                if others:                                 # they may not know everyone who's here
                    link.send({'t': 'gcall-roster', 'gcid': gc.gcid, 'ids': others})
            else:
                self._gc_event(gc)                         # another leg ringing in
            return True
        if self.active_call() or self.cfg.get('status') == 'busy' or len(self.gcalls_live()) > 0:
            link.send({'t': 'call-no', 'cid': c.cid, 'reason': 'busy'})
            self.note(gkey(gid), 'Missed a group call from %s (you were busy).' % self.display_name(pid))
            return True
        gc = GroupCall(self, gcid, gid, norm_id(m.get('by')) or pid)
        gc.state = 'ringing'
        c.gc = gc
        gc.legs[pid] = c
        self.gcalls[gcid] = gc
        self.calls[c.cid] = c
        self.gcall_seen[gid] = {'gcid': gcid, 'ids': [pid], 'ts': _now(), 'by': gc.by}
        self._gc_event(gc)
        return True

    def gcalls_live(self):
        return [g for g in self.gcalls.values() if g.state != 'ended']

    def _leg_active(self, c):
        gc = c.gc
        c.state = 'active'
        c.started = _now()
        c.audio = gc.audio
        if gc.state != 'active':
            gc.state = 'active'
            gc.started = _now()
        self._gc_event(gc)
        self._gc_announce(gc)

    def _leg_ok(self, c, link):
        """Our leg was answered: tell them who else is here so they call them too."""
        self._leg_active(c)
        gc = c.gc
        others = [p for p in gc.in_call() if p != c.pid]
        if others:
            link.send({'t': 'gcall-roster', 'gcid': gc.gcid, 'ids': others})

    def _gc_roster(self, frm, m):
        gc = self.gcalls.get(str(m.get('gcid', '')))
        if not gc or gc.state not in ('active', 'calling') or frm not in gc.legs:
            return
        g = self.groups.get(gc.gid) or {'members': []}
        for p in (norm_id(x) for x in (m.get('ids') or [])[:MAX_CALL]):
            if p and p != self.id and p not in gc.legs and p in g['members'] and len(gc.legs) < MAX_CALL - 1:
                threading.Thread(target=self._gc_dial, args=(gc, p), daemon=True).start()

    def _leg_ended(self, c, reason):
        gc = c.gc
        if gc.legs.get(c.pid) is c:
            del gc.legs[c.pid]
        if gc.audio:
            gc.audio.drop(c.cid)
        if gc.state == 'ended':
            return
        if gc.state == 'ringing':
            if not any(l.state == 'ringing' for l in gc.legs.values()):
                self._gc_end(gc, 'missed')
            return
        if not gc.legs and (gc.state == 'active' or _now() - gc.t0 > 3):
            self._gc_end(gc, 'everyone left' if gc.state == 'active' else 'nobody answered')
            return
        self._gc_event(gc)
        self._gc_announce(gc)

    def _gc_answer(self, gc):
        if gc.state != 'ringing':
            return
        gc.state = 'calling'
        self._gc_media(gc)
        for c in list(gc.legs.values()):
            if c.state == 'ringing':
                c.link.send({'t': 'call-ok', 'cid': c.cid, 'udp': self.port})
                self._leg_active(c)

    def _gc_decline(self, gc, reason='declined'):
        for c in list(gc.legs.values()):
            if c.state == 'ringing':
                c.link.send({'t': 'call-no', 'cid': c.cid, 'reason': reason})
                c.state = 'ended'
        self._gc_end(gc, reason)

    def _gc_hangup(self, gc):
        for c in list(gc.legs.values()):
            if c.state != 'ended' and c.link:
                c.link.send({'t': 'call-end', 'cid': c.cid})
            c.state = 'ended'
        self._gc_end(gc, 'hung up')

    def _gc_end(self, gc, reason):
        if gc.state == 'ended':
            return
        was = gc.state
        remaining = gc.in_call()
        gc.state, gc.reason = 'ended', reason
        for c in list(gc.legs.values()):
            if c.state != 'ended':
                if c.link:
                    c.link.send({'t': 'call-end', 'cid': c.cid})
                c.state = 'ended'
        gc.legs.clear()
        if gc.audio:
            gc.audio.stop()
        key = gc.key
        if gc.started:
            d = int(gc.duration)
            self.note(key, 'Group call ended for you (%d:%02d).' % (d // 60, d % 60))
        elif was == 'ringing':
            self.note(key, 'Missed group call from %s.' % self.display_name(gc.by) if reason != 'declined'
                      else 'You declined a group call.')
        elif reason == 'nobody answered':
            self.note(key, 'Nobody joined the group call.')
        self._gc_event(gc)
        if was == 'active':
            self._gc_announce(gc, ids=remaining)
        threading.Timer(10, lambda: self.gcalls.pop(gc.gcid, None)).start()

    def _gc_event(self, gc):
        self.emit('call', **gc.info())

    def _gc_announce(self, gc, ids=None):
        """Let group members who aren't in the call know who is, so they can join."""
        g = self.groups.get(gc.gid)
        if not g:
            return
        if ids is None:
            ids = gc.in_call() + ([self.id] if gc.state == 'active' else [])
        self.gcall_seen[gc.gid] = {'gcid': gc.gcid, 'ids': ids, 'ts': _now(), 'by': gc.by}
        m = {'t': 'gcall-state', 'gid': gc.gid, 'gcid': gc.gcid, 'ids': ids, 'by': gc.by}
        for p in g['members']:
            if p != self.id and p not in gc.legs:
                l = self.links.get(p)
                if l and not l.closed:
                    l.send(m)
        self.emit('buddies')

    def _gc_state_in(self, frm, m):
        gid, gcid = str(m.get('gid', '')), str(m.get('gcid', ''))
        g = self.groups.get(gid)
        if not g or frm not in g['members'] or not GID_RE.match(gcid):
            return
        mine = self.gcalls.get(gcid)
        if mine and mine.state != 'ended':
            return
        ids = [p for p in (norm_id(x) for x in (m.get('ids') or [])[:MAX_CALL]) if p and p in g['members']]
        old = self.gcall_seen.get(gid)
        if ids:
            self.gcall_seen[gid] = {'gcid': gcid, 'ids': ids, 'ts': _now(), 'by': norm_id(m.get('by')) or frm}
        elif old and old['gcid'] == gcid:
            old['ids'] = [p for p in old['ids'] if p != frm]
            old['ts'] = _now()
        if (not old or not old['ids']) and ids:
            self.note(gkey(gid), 'A group call is going on. Press Call to join.')
        self.emit('buddies')
