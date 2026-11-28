"""Phone link: lets a phone (Aurora Mobile, or any phone browser) use your
Pikes node over your network or tailnet. The phone is a remote for the node
on your computer; your keys never leave the computer.

    GET  /                      the phone page
    GET  /api/state             me, buddies, rooms, the current call
    GET  /api/history?id=&n=    a conversation
    GET  /api/events?since=N    long-poll; {seq, events:[{kind, ...}]}
    POST /api/send   {to, text}       POST /api/nudge {to}
    POST /api/status {status, msg}    POST /api/add {who, alias}

Every /api call needs the pairing code (header X-Pikes-Code, or ?code=).
"""
import collections
import hmac
import http.server
import json
import os
import random
import socketserver
import threading
import time
import urllib.parse

from . import GATEWAY_PORT, discovery

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_CHARS = 'ACDEFGHJKLMNPQRTUVWXY34679'


class _Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class Gateway:
    def __init__(self, node, port=GATEWAY_PORT, host='0.0.0.0'):
        self.n = node
        self.port, self.host = port, host
        code = node.cfg.get('phone_code')
        if not code:
            code = ''.join(random.SystemRandom().choice(CODE_CHARS) for _ in range(6))
            node.cfg['phone_code'] = code
            node.save_cfg()
        self.code = code
        self.events = collections.deque(maxlen=500)
        self.seq = 0
        self.cv = threading.Condition()
        self.fails = {}
        self.httpd = None
        node.listen(self._on_event)

    def _on_event(self, kind, ev):
        if kind not in ('msg', 'msg-state', 'presence', 'typing', 'nudge', 'call', 'buddies', 'nearby', 'room'):
            return
        with self.cv:
            self.seq += 1
            self.events.append(dict(ev, kind=kind, seq=self.seq))
            self.cv.notify_all()

    def urls(self):
        ips = list((self.n.ts or {}).get('self', [])) + discovery.local_ips()
        return ['http://%s:%d/' % (ip, self.port) for ip in ips] or ['http://localhost:%d/' % self.port]

    def start(self):
        gw = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body, ctype='application/json'):
                if not isinstance(body, bytes):
                    body = json.dumps(body).encode()
                self.send_response(code)
                self.send_header('Content-Type', ctype)
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Access-Control-Allow-Origin', '*')
                self.send_header('Access-Control-Allow-Headers', 'X-Pikes-Code, Content-Type')
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                self.wfile.write(body)

            def do_OPTIONS(self):
                self._send(204, b'')

            def _ok(self, q):
                ip = self.client_address[0]
                f = gw.fails.get(ip, [0, 0])
                if f[0] >= 8 and time.time() - f[1] < 300:
                    return False
                code = self.headers.get('X-Pikes-Code') or (q.get('code') or [''])[0]
                if hmac.compare_digest(code.strip().upper(), gw.code):
                    gw.fails.pop(ip, None)
                    return True
                gw.fails[ip] = [f[0] + 1, time.time()]
                return False

            def _route(self, method):
                u = urllib.parse.urlsplit(self.path)
                q = urllib.parse.parse_qs(u.query)
                if method == 'GET' and u.path in ('/', '/index.html'):
                    with open(os.path.join(HERE, 'web', 'phone.html'), 'rb') as f:
                        return self._send(200, f.read(), 'text/html; charset=utf-8')
                if not u.path.startswith('/api/'):
                    return self._send(404, {'error': 'not found'})
                if not self._ok(q):
                    return self._send(403, {'error': 'Wrong pairing code.'})
                body = {}
                if method == 'POST':
                    n = min(int(self.headers.get('Content-Length') or 0), 65536)
                    try:
                        body = json.loads(self.rfile.read(n) or b'{}')
                    except ValueError:
                        return self._send(400, {'error': 'bad JSON'})
                try:
                    return self._send(200, gw.api(method, u.path[5:], q, body))
                except ValueError as e:
                    return self._send(400, {'error': str(e)})

            def do_GET(self):
                self._route('GET')

            def do_POST(self):
                self._route('POST')

        self.httpd = _Server((self.host, self.port), H)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True, name='pikes-gateway').start()
        return self

    def stop(self):
        if self.httpd:
            self.httpd.shutdown()

    def api(self, method, path, q, body):
        n = self.n
        one = lambda k, d='': (q.get(k) or [d])[0]
        if path == 'state':
            c = n.active_call()
            return {'me': {'id': n.id, 'name': n.name, 'status': n.cfg.get('status'), 'msg': n.cfg.get('msg', '')},
                    'buddies': n.buddy_rows(), 'rooms': n.room_rows(), 'call': c.info() if c else None,
                    'seq': self.seq}
        if path == 'history':
            return {'id': one('id'), 'name': n.display_name(one('id')),
                    'entries': n.history(one('id'), int(one('n', '100') or 100))}
        if path == 'events':
            since = int(one('since', '0') or 0)
            wait = min(25.0, float(one('wait', '20') or 20))
            with self.cv:
                if self.seq <= since:
                    self.cv.wait(wait)
                evs = [e for e in self.events if e['seq'] > since]
                return {'seq': self.seq, 'events': evs}
        if method != 'POST':
            raise ValueError('use POST')
        if path == 'send':
            e = n.send_text(body.get('to'), body.get('text', ''))
            return {'entry': e}
        if path == 'nudge':
            return {'ok': n.nudge(body.get('to'))}
        if path == 'status':
            n.set_status(body.get('status'), body.get('msg'))
            return {'ok': True}
        if path == 'add':
            return {'id': n.add_buddy(body.get('who', ''), body.get('alias', ''))}
        raise ValueError('unknown call')
