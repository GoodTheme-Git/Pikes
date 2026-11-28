"""Keeping Pikes running in the background.

Two pieces:
  * start at login: an autostart entry that runs `pikes.py --background`
    (Linux: ~/.config/autostart, Windows: the Startup folder, macOS: a
    LaunchAgent). The window stays hidden until a call or message comes in.
  * one Pikes per profile: the running copy listens on a localhost port
    (written to <profile>/instance.json with a random token). Starting Pikes
    again just tells that copy to show its window.
"""
import json
import os
import secrets
import socket
import sys
import threading

LABEL = 'net.pikes.node'


# -- start at login ---------------------------------------------------------------------
def _cmd(profile=None):
    exe = sys.executable
    if sys.platform == 'win32':
        w = os.path.join(os.path.dirname(exe), 'pythonw.exe')
        exe = w if os.path.isfile(w) else exe
    script = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'pikes.py')
    cmd = [exe, script, '--background']
    if profile and os.path.abspath(os.path.expanduser(profile)) != os.path.abspath(os.path.expanduser('~/.pikes')):
        cmd += ['--profile', os.path.abspath(os.path.expanduser(profile))]
    return cmd


def _path():
    if sys.platform == 'win32':
        return os.path.join(os.environ.get('APPDATA', ''), 'Microsoft', 'Windows', 'Start Menu', 'Programs',
                            'Startup', 'Pikes.vbs')
    if sys.platform == 'darwin':
        return os.path.expanduser('~/Library/LaunchAgents/%s.plist' % LABEL)
    base = os.environ.get('XDG_CONFIG_HOME') or os.path.expanduser('~/.config')
    return os.path.join(base, 'autostart', 'pikes.desktop')


def installed():
    return os.path.isfile(_path())


def install(profile=None):
    cmd = _cmd(profile)
    p = _path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    if sys.platform == 'win32':
        line = ' '.join('""%s""' % c for c in cmd)
        body = 'CreateObject("WScript.Shell").Run "%s", 0, False\r\n' % line
    elif sys.platform == 'darwin':
        args = ''.join('    <string>%s</string>\n' % _xml(c) for c in cmd)
        body = ('<?xml version="1.0" encoding="UTF-8"?>\n'
                '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
                '<plist version="1.0"><dict>\n  <key>Label</key><string>%s</string>\n'
                '  <key>ProgramArguments</key><array>\n%s  </array>\n'
                '  <key>RunAtLoad</key><true/>\n</dict></plist>\n') % (LABEL, args)
    else:
        body = ('[Desktop Entry]\nType=Application\nName=Pikes\nComment=Peer-to-peer calls and texts\n'
                'Exec=%s\nTerminal=false\nX-GNOME-Autostart-enabled=true\n') % ' '.join(_quote(c) for c in cmd)
    with open(p, 'w', encoding='utf-8') as f:
        f.write(body)
    return p


def uninstall():
    try:
        os.remove(_path())
        return True
    except OSError:
        return False


def _xml(s):
    return s.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')


def _quote(s):
    if all(c.isalnum() or c in '/._-+:=' for c in s):
        return s
    return '"%s"' % s.replace('\\', '\\\\').replace('"', '\\"').replace('$', '\\$').replace('`', '\\`')


# -- one copy per profile ------------------------------------------------------------------
def _info_path(profile):
    return os.path.join(os.path.abspath(os.path.expanduser(profile)), 'instance.json')


def poke(profile, cmd='show'):
    """Tell an already running Pikes (same profile) to do `cmd`. True if one answered."""
    try:
        with open(_info_path(profile), encoding='utf-8') as f:
            d = json.load(f)
        with socket.create_connection(('127.0.0.1', int(d['port'])), timeout=2) as s:
            s.sendall(('%s %s\n' % (d['token'], cmd)).encode())
            return s.recv(16).startswith(b'ok')
    except (OSError, ValueError, KeyError):
        return False


class Instance:
    """Claims the profile for this process and receives pokes."""

    def __init__(self, profile, on_cmd):
        self.on_cmd = on_cmd
        self.token = secrets.token_hex(16)
        self.path = _info_path(profile)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(('127.0.0.1', 0))
        self.sock.listen(4)
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        fd = os.open(self.path + '.tmp', os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as f:
            json.dump({'port': self.sock.getsockname()[1], 'token': self.token, 'pid': os.getpid()}, f)
        os.replace(self.path + '.tmp', self.path)
        threading.Thread(target=self._serve, daemon=True, name='pikes-instance').start()

    def _serve(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            try:
                c.settimeout(2)
                line = c.recv(256).decode(errors='replace').strip()
                tok, _, cmd = line.partition(' ')
                if secrets.compare_digest(tok, self.token):
                    c.sendall(b'ok\n')
                    self.on_cmd(cmd or 'show')
                else:
                    c.sendall(b'no\n')
            except OSError:
                pass
            finally:
                c.close()

    def close(self):
        try:
            self.sock.close()
            with open(self.path, encoding='utf-8') as f:
                if json.load(f).get('token') == self.token:
                    os.remove(self.path)
        except (OSError, ValueError):
            pass
