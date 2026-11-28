"""The Pikes sounds, made with numpy the first time they're needed: a door
opening when a buddy signs on, a door closing when they leave, a two-note
ding for messages, a buzz for nudges, and an old-phone ring."""
import os
import shutil
import subprocess
import sys
import threading
import wave

import numpy as np

RATE = 22050


def _tone(freqs, dur, vol=0.35, decay=6.0, kind='sine'):
    t = np.arange(int(RATE * dur)) / RATE
    out = np.zeros_like(t)
    for f in freqs:
        ph = 2 * np.pi * f * t
        out += np.sin(ph) if kind == 'sine' else np.sign(np.sin(ph)) * 0.5
    out *= np.exp(-decay * t) * vol / max(1, len(freqs))
    fade = min(len(t), 200)
    out[:fade] *= np.linspace(0, 1, fade)
    out[-fade:] *= np.linspace(1, 0, fade)
    return out


def _gap(s):
    return np.zeros(int(RATE * s))


def _make():
    return {
        'signon': np.concatenate([_tone([392], .09), _tone([523], .09), _tone([659, 784], .35, decay=4)]),
        'signoff': np.concatenate([_tone([659], .09), _tone([523], .09), _tone([392, 330], .35, decay=4)]),
        'message': np.concatenate([_tone([1046, 1318], .12, decay=12), _tone([1568], .25, decay=10)]),
        'sent': _tone([880], .06, vol=.15, decay=30),
        'nudge': np.concatenate([_tone([90 + i * 7], .04, vol=.6, kind='square', decay=0) for i in range(12)]),
        'ring': np.concatenate([np.concatenate([_tone([440, 480], .4, decay=0.3), _gap(.2)]) for _ in range(2)] + [_gap(1.2)]),
        'hangup': np.concatenate([_tone([480, 620], .25, decay=1), _gap(.1), _tone([480, 620], .25, decay=1)]),
    }


_dir = None
_lock = threading.Lock()


def path(name):
    global _dir
    with _lock:
        if _dir is None:
            d = os.path.join(os.path.expanduser(os.environ.get('PIKES_HOME', '~/.pikes')), 'sounds')
            os.makedirs(d, exist_ok=True)
            for k, v in _make().items():
                p = os.path.join(d, k + '.wav')
                if not os.path.exists(p):
                    with wave.open(p, 'wb') as w:
                        w.setnchannels(1)
                        w.setsampwidth(2)
                        w.setframerate(RATE)
                        w.writeframes((np.clip(v, -1, 1) * 32767).astype('<i2').tobytes())
            _dir = d
    return os.path.join(_dir, name + '.wav')


def play(name):
    def go():
        p = path(name)
        if sys.platform == 'win32':
            import winsound
            winsound.PlaySound(p, winsound.SND_FILENAME | winsound.SND_ASYNC)
            return
        for cmd in (['paplay', p], ['aplay', '-q', p], ['afplay', p], ['ffplay', '-nodisp', '-autoexit', '-loglevel', 'quiet', p]):
            if shutil.which(cmd[0]):
                subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return
    threading.Thread(target=go, daemon=True).start()
