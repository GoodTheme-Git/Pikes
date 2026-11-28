"""Pikes for the desktop (Windows, Linux, macOS): a buddy list, chat windows,
calls and Rooms, in the style of a 2004 messenger. Tkinter only."""
import os
import queue
import shutil
import subprocess
import sys
import time
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

from . import __version__, service, sounds, update
from .groups import is_group
from .node import Node

FONT = ('Tahoma', 9)
FONT_B = ('Tahoma', 9, 'bold')
FONT_BIG = ('Tahoma', 12, 'bold')
C = {'bg': '#eef3fa', 'line': '#9db9dd', 'dark': '#16386b', 'mid': '#3b6fb6', 'light': '#c9dcf5',
     'online': '#2aa02a', 'away': '#e0a000', 'busy': '#d02020', 'offline': '#9aa4ae', 'me': '#1d4f9c', 'them': '#b0222a'}
STATUS_LABEL = {'online': 'Online', 'away': 'Away', 'busy': 'Busy', 'invisible': 'Appear Offline'}
STATE_MARK = {'sending': ' …', 'sent': ' ✓', 'delivered': ' ✓✓', 'mailed': ' ✉', 'pending': ' ⌛'}


def gradient(canvas, w, h, c1, c2):
    canvas.delete('grad')
    r1, g1, b1 = canvas.winfo_rgb(c1)
    r2, g2, b2 = canvas.winfo_rgb(c2)
    for i in range(h):
        k = i / max(1, h - 1)
        col = '#%02x%02x%02x' % (int((r1 + (r2 - r1) * k) / 256), int((g1 + (g2 - g1) * k) / 256),
                                 int((b1 + (b2 - b1) * k) / 256))
        canvas.create_line(0, i, w, i, fill=col, tags='grad')
    canvas.tag_lower('grad')


def peak_logo(canvas, x, y, s=1.0):
    """The Pikes mark: a mountain with a snowcap and a speech bubble tail."""
    pts = [x, y + 30 * s, x + 16 * s, y + 4 * s, x + 24 * s, y + 16 * s, x + 30 * s, y + 9 * s, x + 44 * s, y + 30 * s]
    canvas.create_polygon(pts, fill='#2b5a9e', outline='#0d2a55', width=1)
    canvas.create_polygon(x + 11 * s, y + 12 * s, x + 16 * s, y + 4 * s, x + 21 * s, y + 12 * s,
                          x + 18 * s, y + 10 * s, x + 16 * s, y + 13 * s, x + 13 * s, y + 10 * s, fill='white', outline='')
    canvas.create_polygon(x + 6 * s, y + 30 * s, x + 2 * s, y + 38 * s, x + 16 * s, y + 30 * s, fill='#2b5a9e', outline='#0d2a55')


class Dot:
    """Little round status icons for the tree."""
    cache = {}

    @classmethod
    def get(cls, root, status):
        if status not in cls.cache:
            img = tk.PhotoImage(master=root, width=12, height=12)
            col = C.get(status, C['offline'])
            for yy in range(12):
                for xx in range(12):
                    d = ((xx - 5.5) ** 2 + (yy - 5.5) ** 2) ** 0.5
                    if d <= 5:
                        img.put('#ffffff' if (xx - 4) ** 2 + (yy - 3.5) ** 2 < 2 else col, (xx, yy))
                    elif d <= 5.8:
                        img.put('#55606a', (xx, yy))
            cls.cache[status] = img
        return cls.cache[status]


class PikesApp:
    def __init__(self, node, background=False, relaunch_args=()):
        self.n = node
        self.q = queue.Queue()
        self.relaunch_args = list(relaunch_args)
        self.restart_pending = None
        self.instance = None
        node.listen(lambda k, e: self.q.put((k, e)))
        self.root = tk.Tk()
        if background:
            self.root.withdraw()
        self.root.title('Pikes')
        self.root.geometry('290x560')
        self.root.minsize(240, 380)
        self.root.configure(bg=C['bg'])
        self.root.protocol('WM_DELETE_WINDOW', self.close_main)
        self.chats = {}
        self.call_win = None
        self.rooms_win = None
        self.chan_wins = {}
        self.hosted = None
        self.gateway = None
        self.prev_status = {}
        self._style()
        self._build()
        self.refresh()
        self.root.after(100, self.pump)
        self.root.after(3000, lambda: self.prev_status.update({r['id']: r['status'] for r in self.n.buddy_rows()}))
        if self.n.cfg.get('host_room'):
            self.root.after(500, self.start_hosting)
        if 'autostart_asked' not in self.n.cfg and not background:
            self.root.after(1500, self.ask_autostart)

    def _style(self):
        s = ttk.Style(self.root)
        try:
            s.theme_use('clam')
        except tk.TclError:
            pass
        s.configure('.', font=FONT, background=C['bg'])
        s.configure('Treeview', rowheight=20, background='white', fieldbackground='white', borderwidth=0)
        s.configure('Treeview.Heading', font=FONT_B)
        s.map('Treeview', background=[('selected', '#cfe0f7')], foreground=[('selected', 'black')])
        s.configure('TButton', padding=(8, 3), background='#e8eef7', bordercolor=C['line'])
        s.map('TButton', background=[('active', '#d6e6fb')])
        s.configure('Peak.TButton', font=FONT_B)

    # -- buddy list window ----------------------------------------------------------
    def _build(self):
        r = self.root
        self.head = tk.Canvas(r, height=78, highlightthickness=0, bd=0)
        self.head.pack(fill='x')
        self.head.bind('<Configure>', lambda e: self._draw_head())
        self.name_lbl = tk.Label(r, font=FONT_BIG, fg='white', cursor='hand2')
        self.status_btn = tk.Menubutton(r, font=FONT, fg='white', relief='flat', cursor='hand2',
                                        activeforeground='white')
        m = tk.Menu(self.status_btn, tearoff=0, font=FONT)
        for k in ('online', 'away', 'busy', 'invisible'):
            m.add_command(label=STATUS_LABEL[k], image=Dot.get(r, k if k != 'invisible' else 'offline'),
                          compound='left', command=lambda k=k: self.n.set_status(k))
        m.add_separator()
        m.add_command(label='Change my name...', command=self.rename_me)
        self.status_btn['menu'] = m
        self.msg_var = tk.StringVar(value=self.n.cfg.get('msg', ''))
        self.msg_entry = tk.Entry(r, textvariable=self.msg_var, font=('Tahoma', 8, 'italic'), relief='flat',
                                  bg='#dbe8f8', fg='#36507a', insertbackground='#36507a')
        self.msg_entry.bind('<Return>', lambda e: (self.n.set_status(msg=self.msg_var.get()), self.tree.focus_set()))
        self.msg_entry.bind('<FocusOut>', lambda e: self.n.set_status(msg=self.msg_var.get()))
        self.name_lbl.bind('<Button-1>', lambda e: self.rename_me())

        bar = tk.Frame(r, bg=C['light'], bd=0)
        bar.pack(fill='x')
        for txt, fn in (('+ Buddy', self.add_buddy), ('+ Group', self.new_group), ('Rooms', self.open_rooms),
                        ('My ID', self.show_id)):
            tk.Button(bar, text=txt, font=FONT, relief='flat', bg=C['light'], activebackground='#b4cdef',
                      fg=C['dark'], cursor='hand2', command=fn).pack(side='left', padx=1, pady=1)
        tk.Button(bar, text='☰', font=FONT, relief='flat', bg=C['light'], activebackground='#b4cdef',
                  fg=C['dark'], command=self.menu).pack(side='right', padx=2)

        wrap = tk.Frame(r, bg='white', highlightbackground=C['line'], highlightthickness=1)
        wrap.pack(fill='both', expand=True, padx=6, pady=6)
        self.tree = ttk.Treeview(wrap, show='tree', selectmode='browse')
        self.tree.pack(fill='both', expand=True)
        self.tree.tag_configure('group', font=FONT_B, foreground=C['dark'])
        self.tree.tag_configure('offline', foreground='#8a949e')
        self.tree.tag_configure('nearby', foreground='#406080')
        self.tree.bind('<Double-1>', self._open_sel)
        self.tree.bind('<Return>', self._open_sel)
        self.tree.bind('<Button-3>', self._tree_menu)

        self.foot = tk.Label(r, font=('Tahoma', 8), bg=C['bg'], fg='#56708f', anchor='w')
        self.foot.pack(fill='x', padx=6, pady=(0, 4))

    def _draw_head(self):
        c = self.head
        w = c.winfo_width()
        c.delete('all')
        gradient(c, w, 78, '#4f86cf', '#1f4d93')
        peak_logo(c, 10, 14, 1.15)
        st = self.n.cfg.get('status', 'online')
        c.create_window(66, 8, anchor='nw', window=self.name_lbl)
        c.create_window(64, 32, anchor='nw', window=self.status_btn)
        c.create_window(66, 56, anchor='nw', window=self.msg_entry, width=max(60, w - 76))
        self.name_lbl.configure(text=self.n.name, bg='#4580c8')
        self.status_btn.configure(text='(%s) ▾' % STATUS_LABEL[st], bg='#3870b8', activebackground='#3870b8',
                                  image=Dot.get(self.root, st if st != 'invisible' else 'offline'), compound='left')

    def rename_me(self):
        s = simpledialog.askstring('Pikes', 'Your name, as your buddies see it:', initialvalue=self.n.name,
                                   parent=self.root)
        if s and s.strip():
            self.n.set_status(name=s.strip())

    def refresh(self):
        t = self.tree
        open_groups = {iid: t.item(iid, 'open') for iid in t.get_children()}
        sel = t.selection()
        t.delete(*t.get_children())
        rows = self.n.buddy_rows()
        groups = {}
        for row in rows:
            groups.setdefault(row['group'], []).append(row)
        if 'Buddies' not in groups:
            groups = dict([('Buddies', [])] + list(groups.items()))
        for g, items in groups.items():
            on = sum(1 for x in items if x['status'] != 'offline')
            gid = 'g:' + g
            t.insert('', 'end', iid=gid, text='%s (%d/%d)' % (g, on, len(items)), open=open_groups.get(gid, True),
                     tags=('group',))
            for row in items:
                label = row['name']
                if row['msg']:
                    label += '  – ' + row['msg']
                tags = ['offline'] if row['status'] == 'offline' else (['nearby'] if not row['buddy'] else [])
                t.insert(gid, 'end', iid=row['id'], text=' ' + label, image=Dot.get(self.root, row['status']),
                         tags=tags)
            if not items and g == 'Buddies':
                t.insert(gid, 'end', iid='hint', text='  Click "+ Buddy" to add someone', tags=('offline',))
        for s in sel:
            if t.exists(s):
                t.selection_set(s)
        rooms = self.n.room_rows()
        on = sum(1 for x in rooms if x['state'] == 'online')
        ts = 'tailnet' if self.n.ts else 'no tailnet'
        self.foot.configure(text='Port %d · %d/%d Rooms · LAN %s · %s%s' % (
            self.n.port, on, len(rooms), 'on' if self.n.lan and self.n.lan.running else 'off', ts,
            ' · hosting' if self.hosted else ''))
        self._draw_head()

    def _sel(self):
        s = self.tree.selection()
        return s[0] if s and not s[0].startswith('g:') and s[0] != 'hint' else None

    def _open_sel(self, e=None):
        pid = self._sel()
        if pid:
            self.chat(pid)

    def _tree_menu(self, e):
        iid = self.tree.identify_row(e.y)
        if not iid or iid.startswith('g:') or iid == 'hint':
            return
        self.tree.selection_set(iid)
        m = tk.Menu(self.root, tearoff=0, font=FONT)
        if is_group(iid):
            live = any(r['call_live'] for r in self.n.group_rows() if r['id'] == iid)
            m.add_command(label='Open group chat', command=lambda: self.chat(iid))
            m.add_command(label='Join the call' if live else 'Group call', command=lambda: self.call(iid))
            m.add_separator()
            m.add_command(label='Add people...', command=lambda: self.add_to_group(iid))
            m.add_command(label='Rename group...', command=lambda: self.rename_group(iid))
            m.add_command(label='Leave group', command=lambda: self.leave_group(iid))
            m.tk_popup(e.x_root, e.y_root)
            return
        m.add_command(label='Send a message', command=lambda: self.chat(iid))
        m.add_command(label='Call', command=lambda: self.call(iid))
        m.add_command(label='Nudge', command=lambda: self.n.nudge(iid))
        m.add_separator()
        m.add_command(label='Start a group with %s...' % self.n.display_name(iid),
                      command=lambda: self.new_group([iid]))
        if iid in self.n.buddies:
            m.add_command(label='Rename...', command=lambda: self.rename_buddy(iid))
            m.add_command(label='Move to group...', command=lambda: self.move_buddy(iid))
            m.add_command(label='Addresses...', command=lambda: self.edit_addrs(iid))
            m.add_command(label='Remove from list', command=lambda: self.n.remove_buddy(iid))
        else:
            m.add_command(label='Add to my buddies', command=lambda: self.n.add_buddy(iid))
        m.add_command(label='Copy Pike ID', command=lambda: self.copy(iid))
        m.tk_popup(e.x_root, e.y_root)

    def menu(self):
        m = tk.Menu(self.root, tearoff=0, font=FONT)
        m.add_command(label='Host a Room on this computer...' if not self.hosted else 'Stop hosting my Room',
                      command=self.toggle_hosting)
        m.add_command(label='Phone link...', command=self.phone_link)
        lan = tk.BooleanVar(value=self.n.cfg.get('lan', True))
        m.add_checkbutton(label='Find people on my network (LAN)', variable=lan,
                          command=lambda: self._set_cfg('lan', lan.get(), restart=True))
        ts = tk.BooleanVar(value=self.n.cfg.get('tailscale', True))
        m.add_checkbutton(label='Find people on my tailnet', variable=ts,
                          command=lambda: self._set_cfg('tailscale', ts.get()))
        snd = tk.BooleanVar(value=self.n.cfg.get('sounds', True))
        m.add_checkbutton(label='Sounds', variable=snd, command=lambda: self._set_cfg('sounds', snd.get()))
        listed = tk.BooleanVar(value=self.n.cfg.get('listed', False))
        m.add_checkbutton(label="List me in Rooms' directories", variable=listed,
                          command=lambda: (self._set_cfg('listed', listed.get()), self.n.set_status()))
        m.add_separator()
        auto = tk.BooleanVar(value=service.installed())
        m.add_checkbutton(label='Start Pikes when I log in', variable=auto,
                          command=lambda: self.set_autostart(auto.get()))
        bg = tk.BooleanVar(value=self.n.cfg.get('background', True))
        m.add_checkbutton(label='Keep running when I close the window', variable=bg,
                          command=lambda: self._set_cfg('background', bg.get()))
        au = tk.BooleanVar(value=self.n.cfg.get('auto_update', True))
        m.add_checkbutton(label='Install updates automatically', variable=au,
                          command=lambda: self._set_cfg('auto_update', au.get()),
                          state='normal' if self.n.updater.target else 'disabled')
        m.add_command(label='Check for updates now', command=self.check_updates,
                      state='normal' if self.n.updater.target else 'disabled')
        m.add_separator()
        m.add_command(label='About Pikes', command=lambda: messagebox.showinfo(
            'About Pikes', 'Pikes %s\n\nPeer-to-peer calls and texts. No central server.\n'
                           'Your Pike ID: %s\nProfile: %s' % (__version__, self.n.id, self.n.dir), parent=self.root))
        m.add_command(label='Sign out and quit Pikes', command=self.quit)
        m.tk_popup(self.root.winfo_pointerx(), self.root.winfo_pointery())

    def _set_cfg(self, k, v, restart=False):
        self.n.cfg[k] = v
        self.n.save_cfg()
        if restart:
            messagebox.showinfo('Pikes', 'That takes effect the next time Pikes starts.', parent=self.root)

    def copy(self, text):
        self.root.clipboard_clear()
        self.root.clipboard_append(text)

    def show_id(self):
        addrs = '\n'.join('   ' + a for a in self.n.my_addrs()) or '   (no network)'
        self.copy(self.n.id)
        messagebox.showinfo('My Pike ID', 'Your Pike ID is\n\n      %s\n\n(copied). Give it to people so they can add you.\n\n'
                                          'People on your network or tailnet can also add you by address:\n%s'
                            % (self.n.id, addrs), parent=self.root)

    def add_buddy(self):
        s = simpledialog.askstring('Add a Buddy', "Their Pike ID (like ABCD-EFGH-IJKL-MNOP)\n"
                                                  "or an address (like 100.101.102.103 or host:14115):",
                                   parent=self.root)
        if not s:
            return
        alias = simpledialog.askstring('Add a Buddy', 'A nickname for them (optional):', parent=self.root) or ''
        try:
            pid = self.n.add_buddy(s.strip(), alias.strip())
        except ValueError as e:
            messagebox.showerror('Add a Buddy', str(e), parent=self.root)
            return
        self.refresh()
        self.tree.selection_set(pid) if self.tree.exists(pid) else None

    # -- groups ------------------------------------------------------------------------
    def new_group(self, preselect=()):
        PeoplePicker(self, 'New Group Chat', 'Create', preselect=preselect, ask_name=True,
                     done=lambda name, ids: self.chat(self.n.create_group(name, ids)))

    def add_to_group(self, key):
        g = self.n.group(key)
        if g:
            PeoplePicker(self, 'Add people to %s' % g['name'], 'Add', exclude=g['members'],
                         done=lambda name, ids: self.n.add_to_group(key, ids))

    def rename_group(self, key):
        s = simpledialog.askstring('Rename group', 'New name for the group:', initialvalue=self.n.display_name(key),
                                   parent=self.root)
        if s and s.strip():
            self.n.rename_group(key, s.strip())

    def leave_group(self, key):
        if messagebox.askyesno('Leave group', 'Leave "%s"? You will stop getting its messages.'
                               % self.n.display_name(key), parent=self.root):
            self.n.leave_group(key)
            w = self.chats.get(key)
            if w:
                w.close()

    def rename_buddy(self, pid):
        s = simpledialog.askstring('Rename', 'Nickname for %s:' % pid, initialvalue=self.n.display_name(pid),
                                   parent=self.root)
        if s is not None:
            self.n.set_buddy(pid, alias=s.strip() or None)

    def move_buddy(self, pid):
        s = simpledialog.askstring('Move', 'Group name:', initialvalue=self.n.buddies[pid].get('group', 'Buddies'),
                                   parent=self.root)
        if s:
            self.n.set_buddy(pid, group=s.strip())

    def edit_addrs(self, pid):
        cur = ', '.join(self.n.buddies[pid].get('addrs') or [])
        s = simpledialog.askstring('Addresses', 'Addresses to try for %s (comma separated host:port):\n'
                                   'Last one that worked: %s' % (self.n.display_name(pid),
                                                                 self.n.buddies[pid].get('last_addr', 'none')),
                                   initialvalue=cur, parent=self.root)
        if s is not None:
            self.n.set_buddy(pid, addrs=[a.strip() for a in s.split(',') if a.strip()])

    # -- events -------------------------------------------------------------------------
    def pump(self):
        changed = False
        try:
            while True:
                k, e = self.q.get_nowait()
                if k == '_cmd':
                    self.on_cmd(e['cmd'])
                    continue
                changed |= self.on_event(k, e) is not False
        except queue.Empty:
            pass
        if changed:
            self.refresh()
        if self.call_win:
            self.call_win.tick()
        if self.restart_pending and not self.n.active_call() and time.time() > self.restart_pending:
            self.restart()
            return
        self.root.after(80, self.pump)

    def sound(self, name):
        if self.n.cfg.get('sounds', True):
            sounds.play(name)

    def on_event(self, k, e):
        if k == 'update':
            self.on_update(e)
            return False
        if k == 'msg':
            pid, entry = e['id'], e['entry']
            w = self.chats.get(pid)
            fresh = False
            if entry['dir'] == 'in':
                if self.hidden:
                    notify('%s says' % self.n.display_name(pid), entry.get('text', ''))
                if not w:
                    w = self.chat(pid, focus=False)     # loads history, which already has this entry
                    fresh = True
                    w.top.bell()
                self.sound('message')
                if not w.top.focus_displayof():
                    w.flash()
            if w and not fresh:
                w.add(entry)
            return False
        if k == 'msg-state':
            w = self.chats.get(e['id'])
            if w:
                w.mark(e['mid'], e['state'])
            return False
        if k == 'typing':
            w = self.chats.get(e['id'])
            if w:
                w.typing()
            return False
        if k == 'nudge':
            w = self.chats.get(e['id']) or self.chat(e['id'], focus=False)
            self.sound('nudge')
            w.shake()
            return False
        if k == 'presence':
            pid = e['id']
            st = self.n.presence(pid)[0] if pid != self.n.id else None
            old = self.prev_status.get(pid)
            if pid in self.n.buddies and old is not None and st != old:
                if old == 'offline':
                    self.sound('signon')
                    self.toast('%s has signed in.' % self.n.display_name(pid))
                elif st == 'offline':
                    self.sound('signoff')
            if st is not None:
                self.prev_status[pid] = st
            elif self.root.focus_get() is not self.msg_entry:
                self.msg_var.set(self.n.cfg.get('msg', ''))
            w = self.chats.get(pid)
            if w:
                w.update_head()
        elif k == 'call':
            self.on_call(e)
            return False
        elif k == 'chan':
            key = (e['room'], e['ch'])
            w = self.chan_wins.get(key)
            if w:
                w.add(e['m'])
            return False
        elif k == 'room':
            if self.rooms_win:
                self.rooms_win.refresh()
        elif k == 'buddies':
            for pid, w in list(self.chats.items()):
                if is_group(pid):
                    w.update_head()
        return True

    def toast(self, text):
        """A little 'Buddy has signed in' box in the corner, MSN style."""
        t = tk.Toplevel(self.root)
        t.overrideredirect(True)
        t.attributes('-topmost', True)
        w, h = 220, 70
        sw, sh = t.winfo_screenwidth(), t.winfo_screenheight()
        t.geometry('%dx%d+%d+%d' % (w, h, sw - w - 16, sh - h - 60))
        c = tk.Canvas(t, width=w, height=h, highlightthickness=1, highlightbackground=C['mid'])
        c.pack()
        gradient(c, w, h, '#ffffff', '#cfe0f7')
        peak_logo(c, 10, 14, 0.8)
        c.create_text(56, 16, text='Pikes', anchor='nw', font=FONT_B, fill=C['dark'])
        c.create_text(56, 34, text=text, anchor='nw', font=FONT, fill='black', width=w - 64)
        c.bind('<Button-1>', lambda e: t.destroy())
        t.after(4500, t.destroy)

    # -- chats ---------------------------------------------------------------------------
    def chat(self, pid, focus=True):
        w = self.chats.get(pid)
        if w is None or not w.alive:
            w = ChatWindow(self, pid)
            self.chats[pid] = w
        if focus:
            w.top.deiconify()
            w.top.lift()
            w.entry.focus_set()
        return w

    # -- calls ---------------------------------------------------------------------------
    def call(self, pid):
        try:
            c = self.n.call(pid)
        except ValueError as e:
            messagebox.showerror('Call', str(e))
            return
        self.on_call(c.info())

    def on_call(self, e):
        if e['state'] in ('calling', 'ringing') and (not self.call_win or self.call_win.cid != e['cid']):
            if self.call_win:
                self.call_win.close()
            self.call_win = CallWindow(self, e)
            if e['state'] == 'ringing':
                if self.hidden:
                    notify('Pikes', '%s is calling you' % self.n.display_name(e['id']))
                self.call_win.top.deiconify()
                self.call_win.top.lift()
                try:
                    self.call_win.top.focus_force()
                except tk.TclError:
                    pass
        if self.call_win and self.call_win.cid == e['cid']:
            self.call_win.update(e)

    # -- rooms -----------------------------------------------------------------------------
    def open_rooms(self):
        if self.rooms_win and self.rooms_win.alive:
            self.rooms_win.top.lift()
        else:
            self.rooms_win = RoomsWindow(self)

    def toggle_hosting(self):
        if self.hosted:
            self.hosted.stop()
            self.n.remove_room('127.0.0.1:%d' % self.hosted.port)
            self.hosted = None
            self.n.cfg.pop('host_room', None)
            self.n.save_cfg()
            self.refresh()
            return
        name = simpledialog.askstring('Host a Room', 'Give your Room a name:',
                                      initialvalue="%s's Room" % self.n.name, parent=self.root)
        if not name:
            return
        pw = simpledialog.askstring('Host a Room', 'Password to join (leave empty to let anyone in):',
                                    parent=self.root) or ''
        self.n.cfg['host_room'] = {'name': name, 'password': pw}
        self.n.save_cfg()
        self.start_hosting(show=True)

    def start_hosting(self, show=False):
        from .room import Room
        hr = self.n.cfg.get('host_room') or {}
        try:
            self.hosted = Room(os.path.join(self.n.dir, 'room'), hr.get('name', 'Pikes Room'), '',
                               hr.get('password', ''), log=lambda s: None).start()
        except OSError as e:
            messagebox.showerror('Host a Room', 'Could not open port 14116:\n%s' % e, parent=self.root)
            return
        self.n.add_room('127.0.0.1:%d#%s' % (self.hosted.port, self.hosted.id), hr.get('password', ''))
        self.refresh()
        if show:
            addrs = '\n'.join('   %s#%s' % (a.rsplit(':', 1)[0] + ':%d' % self.hosted.port, self.hosted.id)
                              for a in self.n.my_addrs())
            self.copy(self.n.my_addrs()[0].rsplit(':', 1)[0] + ':%d#%s' % (self.hosted.port, self.hosted.id)
                      if self.n.my_addrs() else '')
            messagebox.showinfo('Host a Room', 'Your Room is open while Pikes runs.\n\nPeople join with:\n%s\n\n'
                                               '(first one copied). For people outside your network, share your '
                                               'tailnet address, or forward TCP %d on your router.'
                                % (addrs, self.hosted.port), parent=self.root)

    def phone_link(self):
        from .gateway import Gateway
        if not self.gateway:
            try:
                self.gateway = Gateway(self.n).start()
            except OSError as e:
                messagebox.showerror('Phone link', str(e), parent=self.root)
                return
        g = self.gateway
        urls = '\n'.join('   ' + u for u in g.urls())
        messagebox.showinfo('Phone link', 'Open this on your phone (same network or tailnet):\n\n%s\n\n'
                                          'Pairing code:  %s\n\nIn COS Aurora Mobile, open Pikes and enter '
                                          'this computer\'s address and the code.' % (urls, g.code),
                            parent=self.root)

    # -- background / updates ----------------------------------------------------------
    @property
    def hidden(self):
        try:
            return self.root.state() == 'withdrawn'
        except tk.TclError:
            return True

    def show(self):
        self.root.deiconify()
        self.root.lift()
        try:
            self.root.focus_force()
        except tk.TclError:
            pass

    def on_cmd(self, cmd):
        if cmd == 'show':
            self.show()
        elif cmd == 'quit':
            self.quit()

    def close_main(self):
        if not self.n.cfg.get('background', True):
            return self.quit()
        self.root.withdraw()
        if not self.n.cfg.get('told_background'):
            self.n.cfg['told_background'] = True
            self.n.save_cfg()
            self.toast('Pikes is still running, so calls and messages get through. '
                       'Open Pikes again to see it.')

    def ask_autostart(self):
        self.n.cfg['autostart_asked'] = True
        self.n.save_cfg()
        if service.installed():
            return
        if messagebox.askyesno('Pikes', 'Start Pikes when you log in?\n\nIt waits quietly in the background, '
                                        'so buddies can call and message you without the window open.',
                               parent=self.root):
            self.set_autostart(True)

    def set_autostart(self, on):
        try:
            if on:
                service.install(self.n.dir)
                self.n.cfg['background'] = True
                self.n.save_cfg()
            else:
                service.uninstall()
        except OSError as e:
            messagebox.showerror('Pikes', 'Could not change the login item:\n%s' % e, parent=self.root)

    def check_updates(self):
        if not self.n.cfg.get('auto_update', True):
            self._set_cfg('auto_update', True)
        self.n.updater.check_now()
        self.toast('Looking for a newer Pikes (you have %s)...' % self.n.updater.version)

    def on_update(self, e):
        v = e.get('version')
        if e['state'] == 'ready':
            notes = (' ' + e['notes']) if e.get('notes') else ''
            self.toast('Pikes %s is installed.%s Restarting in a moment%s.' %
                       (v, notes[:80], ', after your call' if self.n.active_call() else ''))
            self.restart_pending = time.time() + 8
        elif e['state'] == 'failed':
            self.toast('Pikes %s could not be installed: %s' % (v, e.get('error', '')[:100]))

    def _shutdown(self):
        try:
            self.n.stop()
            if self.hosted:
                self.hosted.stop()
            if self.gateway:
                self.gateway.stop()
        finally:
            if self.instance:
                self.instance.close()

    def restart(self):
        args = [a for a in self.relaunch_args if a != '--background']
        if self.hidden:
            args.append('--background')
        self._shutdown()
        self.root.destroy()
        update.relaunch(args)

    def quit(self):
        try:
            self._shutdown()
        finally:
            self.root.destroy()

    def run(self):
        self.root.mainloop()


class ChatWindow:
    def __init__(self, app, pid):
        self.app, self.n, self.pid = app, app.n, pid
        self.is_group = is_group(pid)
        self.alive = True
        self.marks = {}
        self.last_typing = 0
        self.sent_typing = 0
        t = self.top = tk.Toplevel(app.root)
        t.geometry('460x420')
        t.minsize(320, 260)
        t.configure(bg=C['bg'])
        t.protocol('WM_DELETE_WINDOW', self.close)
        head = tk.Frame(t, bg=C['light'])
        head.pack(fill='x')
        self.to_lbl = tk.Label(head, font=FONT_B, bg=C['light'], fg=C['dark'], anchor='w')
        self.to_lbl.pack(side='left', padx=8, pady=6)
        self.call_btn = ttk.Button(head, text='☎ Call', command=lambda: app.call(pid))
        self.call_btn.pack(side='right', padx=4, pady=4)
        if self.is_group:
            ttk.Button(head, text='+ People', command=lambda: app.add_to_group(pid)).pack(side='right', pady=4)
        else:
            ttk.Button(head, text='Nudge', command=self.nudge).pack(side='right', pady=4)
        self.sub = tk.Label(t, font=('Tahoma', 8), bg=C['bg'], fg='#56708f', anchor='w')
        self.sub.pack(fill='x', padx=8)

        body = tk.Frame(t, bg='white', highlightbackground=C['line'], highlightthickness=1)
        body.pack(fill='both', expand=True, padx=8, pady=(2, 4))
        self.text = tk.Text(body, wrap='word', font=('Verdana', 9), relief='flat', bd=6, state='disabled',
                            cursor='arrow', spacing1=2, spacing3=2)
        sb = ttk.Scrollbar(body, command=self.text.yview)
        self.text['yscrollcommand'] = sb.set
        sb.pack(side='right', fill='y')
        self.text.pack(fill='both', expand=True)
        self.text.tag_configure('me', foreground=C['me'], font=('Verdana', 9, 'bold'))
        self.text.tag_configure('them', foreground=C['them'], font=('Verdana', 9, 'bold'))
        self.text.tag_configure('sys', foreground='#7a8794', font=('Verdana', 8, 'italic'))
        self.text.tag_configure('time', foreground='#a0aab4', font=('Verdana', 7))
        self.text.tag_configure('state', foreground='#7aa0c8', font=('Verdana', 7))
        self.text.tag_configure('body', lmargin1=12, lmargin2=12)

        self.typing_lbl = tk.Label(t, font=('Tahoma', 8, 'italic'), bg=C['bg'], fg='#56708f', anchor='w')
        self.typing_lbl.pack(fill='x', padx=8)
        bottom = tk.Frame(t, bg=C['bg'])
        bottom.pack(fill='x', padx=8, pady=(0, 8))
        self.entry = tk.Text(bottom, height=3, wrap='word', font=('Verdana', 9), relief='solid', bd=1,
                             highlightthickness=0)
        self.entry.pack(side='left', fill='both', expand=True)
        ttk.Button(bottom, text='Send', style='Peak.TButton', command=self.send).pack(side='right', fill='y', padx=(6, 0))
        self.entry.bind('<Return>', self._enter)
        self.entry.bind('<KeyRelease>', self._typed)
        for e in self.n.history(pid, 200):
            self.add(e, quiet=True)
        self.update_head()

    def update_head(self):
        if not self.alive:
            return
        name = self.n.display_name(self.pid)
        st, msg, via = self.n.presence(self.pid)
        if self.is_group:
            row = next((r for r in self.n.group_rows() if r['id'] == self.pid), None)
            self.top.title('%s - Group Chat' % name)
            self.to_lbl.configure(text='Group: %s' % name, image=Dot.get(self.app.root, st), compound='left')
            if row is None:
                self.sub.configure(text='You are not in this group any more.')
                return
            c = self.n.active_call()
            mine = c is not None and getattr(c, 'gcid', None) and c.gid == self.pid[2:]
            self.call_btn.configure(text='☎ In the call' if mine else ('☎ Join call' if row['call_live'] else '☎ Group call'),
                                    state='disabled' if mine else 'normal')
            self.sub.configure(text='With %s · %s' % (msg or 'nobody yet', row['msg']))
            return
        self.top.title('%s - Conversation' % name)
        self.to_lbl.configure(text='To: %s  <%s>' % (name, self.pid), image=Dot.get(self.app.root, st), compound='left')
        how = {'direct': 'connected directly', 'room': 'through a Room', 'lan': 'on your network',
               'tailnet': 'on your tailnet'}.get(via, '')
        self.sub.configure(text='%s%s%s' % (STATUS_LABEL.get(st, 'Offline') if st != 'offline' else
                                            'Offline (messages are delivered when they come back)',
                                            ' · ' + how if how else '', ' · "%s"' % msg if msg else ''))

    def add(self, e, quiet=False):
        t = self.text
        t.configure(state='normal')
        when = time.strftime('%H:%M', time.localtime(e.get('ts', time.time())))
        if e['dir'] == 'sys':
            t.insert('end', '  %s  ' % e['text'], 'sys')
            t.insert('end', when + '\n', 'time')
        else:
            me = e['dir'] == 'out'
            who = self.n.name if me else self.n.display_name(e.get('from') or self.pid)
            t.insert('end', '%s says:' % who, 'me' if me else 'them')
            t.insert('end', '  ' + when, 'time')
            if me:
                mark = 'm' + e['mid']
                t.insert('end', STATE_MARK.get(e.get('state'), ''), ('state', mark))
                self.marks[e['mid']] = mark
            t.insert('end', '\n' + e['text'] + '\n', 'body')
        t.configure(state='disabled')
        t.see('end')
        if e['dir'] == 'in':
            self.typing_lbl.configure(text='')

    def mark(self, mid, state):
        mark = self.marks.get(mid)
        if not mark:
            return
        r = self.text.tag_ranges(mark)
        if r:
            self.text.configure(state='normal')
            self.text.delete(r[0], r[1])
            self.text.insert(r[0], STATE_MARK.get(state, ''), ('state', mark))
            self.text.configure(state='disabled')

    def typing(self):
        if self.is_group:
            return
        self.typing_lbl.configure(text='%s is typing a message...' % self.n.display_name(self.pid))
        self.last_typing = time.time()
        self.top.after(4000, lambda: time.time() - self.last_typing > 3.5 and self.alive and
                       self.typing_lbl.configure(text=''))

    def _typed(self, e):
        if e.keysym not in ('Return',) and time.time() - self.sent_typing > 3:
            self.sent_typing = time.time()
            self.n.typing(self.pid)

    def _enter(self, e):
        if e.state & 1:          # shift+enter: new line
            return None
        self.send()
        return 'break'

    def send(self):
        s = self.entry.get('1.0', 'end').strip()
        if not s:
            return
        self.entry.delete('1.0', 'end')
        self.n.send_text(self.pid, s)

    def nudge(self):
        if not self.n.nudge(self.pid):
            self.add({'dir': 'sys', 'text': 'You can only nudge someone who is online.', 'ts': time.time()})
        else:
            self.shake()

    def shake(self):
        t = self.top
        t.deiconify()
        t.lift()
        t.update_idletasks()
        x, y = t.winfo_x(), t.winfo_y()
        for i, (dx, dy) in enumerate([(8, 0), (-8, 4), (6, -4), (-6, 2), (4, -2), (-4, 0), (2, 2), (0, 0)] * 2):
            t.after(i * 30, lambda dx=dx, dy=dy: t.geometry('+%d+%d' % (x + dx, y + dy)))

    def flash(self):
        try:
            self.top.attributes('-topmost', True)
            self.top.after(200, lambda: self.top.attributes('-topmost', False))
        except tk.TclError:
            pass

    def close(self):
        self.alive = False
        self.app.chats.pop(self.pid, None)
        self.top.destroy()


class CallWindow:
    def __init__(self, app, e):
        self.app, self.n, self.cid, self.pid = app, app.n, e['cid'], e['id']
        self.ring_next = 0
        self.state = e['state']
        self.info = e
        self.group = bool(e.get('group'))
        t = self.top = tk.Toplevel(app.root)
        t.title('Pikes Group Call' if self.group else 'Pikes Call')
        t.geometry('300x250')
        t.resizable(False, False)
        t.attributes('-topmost', True)
        t.protocol('WM_DELETE_WINDOW', self.hang)
        self.c = tk.Canvas(t, width=300, height=180, highlightthickness=0)
        self.c.pack()
        gradient(self.c, 300, 180, '#24508f', '#0b2147')
        peak_logo(self.c, 128, 14, 1.0)
        self.c.create_text(150, 70, text=self.n.display_name(self.pid), font=('Tahoma', 14, 'bold'), fill='white')
        self.c.create_text(150, 94, text='', font=FONT, fill='#cfe0f7', tags='state')
        self.c.create_text(150, 116, text='', font=('Tahoma', 18), fill='white', tags='timer')
        self.c.create_text(150, 168, text='', font=('Tahoma', 7), fill='#8fb0da', tags='path')
        self.c.create_text(150, 154, text='', font=('Tahoma', 7), fill='#cfe0f7', tags='people', width=280)
        self.btns = tk.Frame(t, bg=C['bg'])
        self.btns.pack(fill='both', expand=True)
        self.update(e)

    def _buttons(self):
        for w in self.btns.winfo_children():
            w.destroy()
        b = lambda txt, fn, col: tk.Button(self.btns, text=txt, font=FONT_B, fg='white', bg=col, activebackground=col,
                                          relief='flat', padx=14, pady=6, command=fn)
        if self.state == 'ringing':
            b('Answer', lambda: self.n.answer(self.cid), '#2f9a3a').pack(side='left', expand=True, pady=12)
            b('Decline', lambda: self.n.decline(self.cid), '#c0302a').pack(side='left', expand=True, pady=12)
        elif self.state in ('calling', 'active'):
            if self.state == 'active':
                self.mute_btn = b('Mute', lambda: self.n.mute(self.cid), '#56708f')
                self.mute_btn.pack(side='left', expand=True, pady=12)
            b('Hang Up', self.hang, '#c0302a').pack(side='left', expand=True, pady=12)
        else:
            b('Close', self.close, '#56708f').pack(expand=True, pady=12)

    def update(self, e):
        changed = e['state'] != getattr(self, '_drawn_state', None)
        self.state = e['state']
        self.info = e
        label = {'calling': 'Calling...', 'ringing': 'is calling you!', 'active': 'Connected',
                 'ended': 'Call ended (%s)' % e.get('reason', '')}[e['state']]
        if self.group:
            label = {'calling': 'Calling the group...',
                     'ringing': '%s started a group call' % self.n.display_name(e.get('by', '')),
                     'active': 'Group call', 'ended': 'Group call ended'}[e['state']]
            live = [p['name'] for p in e.get('people', []) if p['state'] == 'active']
            wait = [p['name'] for p in e.get('people', []) if p['state'] in ('calling', 'ringing')]
            txt = ('With ' + ', '.join(live)) if live else ''
            if wait and e['state'] != 'ringing':
                txt += (' · ' if txt else '') + 'ringing ' + ', '.join(wait)
            self.c.itemconfigure('people', text=txt)
        if e.get('error'):
            label = e['error']
        self.c.itemconfigure('state', text=label)
        self.c.itemconfigure('path', text=e.get('path', ''))
        if changed:
            self._drawn_state = e['state']
            self._buttons()
            if e['state'] == 'ended':
                self.app.sound('hangup')
                self.top.after(2500, self.close)
        if e['state'] == 'active' and hasattr(self, 'mute_btn'):
            self.mute_btn.configure(text='Unmute' if e.get('muted') else 'Mute')

    def tick(self):
        if not self.top.winfo_exists():
            return
        c = self.n.gcalls.get(self.cid) or self.n.calls.get(self.cid)
        if self.state in ('ringing', 'calling') and time.time() > self.ring_next:
            self.ring_next = time.time() + 3
            if self.state == 'ringing':
                self.app.sound('ring')
        if c and c.state == 'active':
            d = int(c.duration)
            self.c.itemconfigure('timer', text='%d:%02d' % (d // 60, d % 60))
            a = c.audio
            self.c.delete('meter')
            for i, (lv, lab) in enumerate(((a.mic_level if a else 0, 'mic'), (a.spk_level if a else 0, 'spk'))):
                y = 136 + i * 12
                self.c.create_text(70, y, text=lab, fill='#8fb0da', font=('Tahoma', 7), anchor='e', tags='meter')
                self.c.create_rectangle(76, y - 3, 226, y + 3, outline='#3a5f94', tags='meter')
                self.c.create_rectangle(76, y - 3, 76 + int(150 * lv), y + 3, fill='#6fd36f', outline='', tags='meter')

    def hang(self):
        if self.state == 'ringing':
            self.n.decline(self.cid)
        elif self.state in ('calling', 'active'):
            self.n.hangup(self.cid)
        else:
            self.close()

    def close(self):
        if self.app.call_win is self:
            self.app.call_win = None
        try:
            self.top.destroy()
        except tk.TclError:
            pass


class PeoplePicker:
    """Pick buddies (and a name) for a group chat."""

    def __init__(self, app, title, verb, done, preselect=(), exclude=(), ask_name=False):
        self.app, self.done = app, done
        t = self.top = tk.Toplevel(app.root)
        t.title(title)
        t.geometry('300x380')
        t.configure(bg=C['bg'])
        t.transient(app.root if not app.hidden else None)
        self.name = tk.StringVar()
        if ask_name:
            tk.Label(t, text='Group name (optional):', font=FONT, bg=C['bg'], anchor='w').pack(fill='x', padx=10, pady=(10, 0))
            tk.Entry(t, textvariable=self.name, font=FONT).pack(fill='x', padx=10)
        tk.Label(t, text='Who is in it? (click to pick, any number)', font=FONT, bg=C['bg'],
                 anchor='w').pack(fill='x', padx=10, pady=(10, 0))
        self.rows = [r for r in app.n.buddy_rows() if not r.get('is_group') and r['buddy'] and r['id'] not in exclude]
        lb = self.lb = tk.Listbox(t, selectmode='multiple', font=FONT, activestyle='none',
                                  highlightthickness=1, highlightbackground=C['line'])
        lb.pack(fill='both', expand=True, padx=10, pady=4)
        for i, r in enumerate(self.rows):
            lb.insert('end', '  %s%s' % (r['name'], '' if r['status'] == 'offline' else '   (%s)' % r['status']))
            if r['id'] in preselect:
                lb.selection_set(i)
        if not self.rows:
            lb.insert('end', '  (add some buddies first)')
        bar = tk.Frame(t, bg=C['bg'])
        bar.pack(fill='x', padx=10, pady=(0, 10))
        ttk.Button(bar, text='Cancel', command=t.destroy).pack(side='right')
        ttk.Button(bar, text=verb, style='Peak.TButton', command=self.ok).pack(side='right', padx=6)

    def ok(self):
        ids = [self.rows[i]['id'] for i in self.lb.curselection() if i < len(self.rows)]
        if not ids:
            messagebox.showinfo('Pikes', 'Pick at least one person.', parent=self.top)
            return
        self.top.destroy()
        try:
            self.done(self.name.get().strip(), ids)
        except ValueError as e:
            messagebox.showerror('Pikes', str(e), parent=self.app.root)


class RoomsWindow:
    def __init__(self, app):
        self.app, self.n = app, app.n
        self.alive = True
        t = self.top = tk.Toplevel(app.root)
        t.title('Pikes Rooms')
        t.geometry('520x340')
        t.configure(bg=C['bg'])
        t.protocol('WM_DELETE_WINDOW', self.close)
        tk.Label(t, text='Pikes Rooms help people find and reach you when a direct connection can\'t. '
                         'Anyone can run one. Your private chats stay end-to-end encrypted through them.',
                 font=FONT, bg=C['bg'], fg='#36507a', wraplength=500, justify='left').pack(fill='x', padx=8, pady=6)
        self.tree = ttk.Treeview(t, columns=('addr', 'state', 'users'), show='headings', height=8)
        for col, w, txt in (('addr', 240, 'Room'), ('state', 140, 'Status'), ('users', 70, 'People')):
            self.tree.heading(col, text=txt)
            self.tree.column(col, width=w)
        self.tree.pack(fill='both', expand=True, padx=8)
        bar = tk.Frame(t, bg=C['bg'])
        bar.pack(fill='x', padx=8, pady=8)
        ttk.Button(bar, text='Add a Room...', command=self.add).pack(side='left')
        ttk.Button(bar, text='Remove', command=self.remove).pack(side='left', padx=4)
        ttk.Button(bar, text='Join a channel...', command=self.join).pack(side='left')
        ttk.Button(bar, text='Host one here...' if not app.hosted else 'Stop hosting',
                   command=lambda: (app.toggle_hosting(), self.refresh())).pack(side='right')
        self.refresh()

    def refresh(self):
        if not self.alive:
            return
        self.tree.delete(*self.tree.get_children())
        for r in self.n.room_rows():
            st = r['state'] + (': ' + r['error'] if r['error'] and r['state'] != 'online' else '')
            self.tree.insert('', 'end', iid=r['addr'], values=('%s  (%s)' % (r['name'], r['addr']) if r['name'] != r['addr']
                                                                else r['addr'], st, r['users'] or ''))

    def add(self):
        s = simpledialog.askstring('Add a Room', 'Room address (host:port, or host:port#ROOMID):', parent=self.top)
        if not s:
            return
        pw = simpledialog.askstring('Add a Room', 'Password (if it has one):', parent=self.top) or ''
        try:
            self.n.add_room(s.strip(), pw)
        except ValueError as e:
            messagebox.showerror('Add a Room', str(e), parent=self.top)
        self.refresh()

    def remove(self):
        for s in self.tree.selection():
            self.n.remove_room(s)
        self.refresh()

    def join(self):
        sel = self.tree.selection()
        rooms = [self.n.rooms[s] for s in sel if s in self.n.rooms] or [r for r in self.n.rooms.values() if r.online]
        if not rooms or not rooms[0].online:
            messagebox.showinfo('Join', 'Pick a Room that is online first.', parent=self.top)
            return
        ch = simpledialog.askstring('Join a channel', 'Channel name:', initialvalue='#general', parent=self.top)
        if ch:
            ch = '#' + ch.strip().lstrip('#').lower()
            room = rooms[0]
            key = (room.addr, ch)
            if key not in self.app.chan_wins:
                self.app.chan_wins[key] = ChannelWindow(self.app, room, ch)
            room.join(ch)

    def close(self):
        self.alive = False
        self.top.destroy()


class ChannelWindow:
    def __init__(self, app, room, ch):
        self.app, self.room, self.ch = app, room, ch
        t = self.top = tk.Toplevel(app.root)
        t.title('%s on %s' % (ch, room.info.get('name') or room.addr))
        t.geometry('480x400')
        t.configure(bg=C['bg'])
        t.protocol('WM_DELETE_WINDOW', self.close)
        tk.Label(t, text='Channels are not end-to-end encrypted: the Room host can read them.',
                 font=('Tahoma', 8, 'italic'), bg=C['bg'], fg='#8a6a20').pack(fill='x', padx=8, pady=(4, 0))
        self.text = tk.Text(t, wrap='word', font=('Verdana', 9), relief='solid', bd=1, state='disabled')
        self.text.pack(fill='both', expand=True, padx=8, pady=4)
        self.text.tag_configure('who', foreground=C['them'], font=('Verdana', 9, 'bold'))
        self.text.tag_configure('me', foreground=C['me'], font=('Verdana', 9, 'bold'))
        self.text.tag_configure('sys', foreground='#7a8794', font=('Verdana', 8, 'italic'))
        self.entry = ttk.Entry(t)
        self.entry.pack(fill='x', padx=8, pady=(0, 8))
        self.entry.bind('<Return>', lambda e: self.send())
        for m in list(room.chans.get(ch, [])):
            self.add(m)

    def add(self, m):
        t = self.text
        t.configure(state='normal')
        if m.get('kind') == 'say':
            mine = m.get('from') == self.app.n.id
            t.insert('end', '<%s> ' % (m.get('name') or m.get('from')), 'me' if mine else 'who')
            t.insert('end', m.get('text', '') + '\n')
        else:
            t.insert('end', '* %s %s\n' % (m.get('name'), 'joined' if m.get('kind') == 'join' else 'left'), 'sys')
        t.configure(state='disabled')
        t.see('end')

    def send(self):
        s = self.entry.get().strip()
        if s:
            self.room.say(self.ch, s)
            self.entry.delete(0, 'end')

    def close(self):
        self.room.part(self.ch)
        self.app.chan_wins.pop((self.room.addr, self.ch), None)
        self.top.destroy()


def main(argv):
    import argparse
    ap = argparse.ArgumentParser(prog='pikes')
    ap.add_argument('--profile', default=os.environ.get('PIKES_HOME', '~/.pikes'))
    ap.add_argument('--name')
    ap.add_argument('--port', type=int)
    ap.add_argument('--background', action='store_true', help='start hidden; pop up for calls and messages')
    a, _ = ap.parse_known_args(argv)
    os.environ['PIKES_HOME'] = a.profile
    if service.poke(a.profile, 'ping' if a.background else 'show'):
        print('Pikes is already running for this profile%s.' % ('' if a.background else '; showing it'))
        return
    node = Node(a.profile, a.name, a.port).start()
    relaunch = ['--profile', a.profile] + (['--name', a.name] if a.name else []) + \
        (['--port', str(a.port)] if a.port else [])
    app = PikesApp(node, background=a.background, relaunch_args=relaunch)
    try:
        app.instance = service.Instance(a.profile, lambda cmd: app.q.put(('_cmd', {'cmd': cmd})))
    except OSError:
        pass
    app.run()


def notify(title, text):
    """A desktop notification while the window is hidden (the toast shows too)."""
    try:
        if sys.platform.startswith('linux') and shutil.which('notify-send'):
            subprocess.Popen(['notify-send', '-a', 'Pikes', title, text[:200]],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass
