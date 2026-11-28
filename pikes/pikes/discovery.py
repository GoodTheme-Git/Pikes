"""Finding people without a server.

LAN: every node broadcasts a small beacon on UDP 14117 every few seconds
     {"pikes":1, "id", "name", "port", "status"}  (not sent while Invisible)
Tailscale: `tailscale status --json` lists the tailnet's machines; the node
     knocks on each online one's Pikes port to see who is there.
"""
import json
import os
import shutil
import socket
import subprocess
import threading
import time

from . import LAN_PORT


def local_ips():
    ips = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('10.255.255.255', 1))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    return sorted(ip for ip in ips if not ip.startswith('127.'))


class LanBeacon:
    def __init__(self, get_beacon, on_peer, port=LAN_PORT, every=5.0):
        self.get_beacon = get_beacon      # () -> dict or None (None = stay quiet)
        self.on_peer = on_peer            # (beacon_dict, ip)
        self.port, self.every = port, every
        self.running = False
        self.sock = None

    def start(self):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, 'SO_REUSEPORT'):
                try:
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                except OSError:
                    pass
            s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            s.bind(('', self.port))
            s.settimeout(1.0)
        except OSError:
            return False
        self.sock = s
        self.running = True
        threading.Thread(target=self._rx, daemon=True, name='pikes-lan-rx').start()
        threading.Thread(target=self._tx, daemon=True, name='pikes-lan-tx').start()
        return True

    def stop(self):
        self.running = False

    def _tx(self):
        while self.running:
            b = self.get_beacon()
            if b:
                data = json.dumps(b).encode()
                for dest in ('255.255.255.255', '127.255.255.255'):
                    try:
                        self.sock.sendto(data, (dest, self.port))
                    except OSError:
                        pass
            time.sleep(self.every)

    def _rx(self):
        while self.running:
            try:
                data, (ip, _p) = self.sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                time.sleep(1)
                continue
            try:
                b = json.loads(data)
                if isinstance(b, dict) and b.get('pikes') == 1 and b.get('id'):
                    self.on_peer(b, ip)
            except ValueError:
                pass


def tailscale_bin():
    for c in (shutil.which('tailscale'), '/Applications/Tailscale.app/Contents/MacOS/Tailscale',
              r'C:\Program Files\Tailscale\tailscale.exe'):
        if c and os.path.exists(c):
            return c
    return None


def tailscale_status():
    """-> {'self': [ips], 'peers': [{'name', 'ips', 'online'}]} or None."""
    tb = tailscale_bin()
    if not tb:
        return None
    try:
        out = subprocess.run([tb, 'status', '--json'], capture_output=True, timeout=5).stdout
        st = json.loads(out)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if st.get('BackendState') not in (None, 'Running'):
        return None
    me = st.get('Self') or {}
    peers = []
    for p in (st.get('Peer') or {}).values():
        ips = [ip for ip in p.get('TailscaleIPs') or [] if '.' in ip]
        if ips:
            peers.append({'name': (p.get('HostName') or p.get('DNSName') or '?').split('.')[0],
                          'ips': ips, 'online': bool(p.get('Online'))})
    return {'self': [ip for ip in me.get('TailscaleIPs') or [] if '.' in ip],
            'name': (me.get('HostName') or '').split('.')[0], 'peers': peers}
