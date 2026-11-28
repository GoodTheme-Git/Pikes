"""Voice: 16 kHz mono, 20 ms frames, G.711 mu-law (so 320 bytes a frame,
~128 kbit/s). Old-school on purpose: no codec library to install, and it
sounds like a 2005 VoIP call. Fine on a LAN or a tailnet.

Backends, first one that works:
    sounddevice   (pip install sounddevice; Windows/macOS/Linux)
    pulse         parec / pacat (PulseAudio or PipeWire)
    alsa          arecord / aplay
    tone          a test tone and a sink that just counts (for tests, no audio hardware)
"""
import os
import shutil
import subprocess
import threading
import time

import numpy as np

RATE = 16000
FRAME = 320                  # samples per 20 ms
FRAME_BYTES = FRAME * 2      # s16le
CODEC = 'ulaw16'

# -- mu-law (ITU G.711) -----------------------------------------------------------
_BIAS, _CLIP = 0x84, 32635


def _ulaw_table():
    out = np.zeros(256, dtype=np.int16)
    for i in range(256):
        u = ~i & 0xFF
        sign, exp, man = u & 0x80, (u >> 4) & 7, u & 0x0F
        s = ((man << 3) + _BIAS) << exp
        s -= _BIAS
        out[i] = -s if sign else s
    return out


_DEC = _ulaw_table()


def ulaw_encode(pcm):
    x = np.frombuffer(pcm, dtype='<i2').astype(np.int32)
    sign = np.where(x < 0, 0x80, 0)
    x = np.minimum(np.abs(x), _CLIP) + _BIAS
    exp = np.floor(np.log2(x)).astype(np.int32) - 7
    exp = np.clip(exp, 0, 7)
    man = (x >> (exp + 3)) & 0x0F
    return (~(sign | (exp << 4) | man) & 0xFF).astype(np.uint8).tobytes()


def ulaw_decode(data):
    return _DEC[np.frombuffer(data, dtype=np.uint8)].astype('<i2').tobytes()


def level(pcm):
    """0..1 loudness of a frame, for the meters."""
    if not pcm:
        return 0.0
    x = np.frombuffer(pcm, dtype='<i2').astype(np.float32)
    rms = float(np.sqrt(np.mean(x * x))) / 32768.0
    return min(1.0, rms * 4)


# -- jitter buffer ----------------------------------------------------------------
class Jitter:
    """Frames arrive with sequence numbers, maybe late or out of order. pop()
    gives one 20 ms frame of PCM: the next in order, or silence if it is
    missing. It waits for ~3 frames before starting and drops the backlog if
    it gets more than ~200 ms behind."""

    def __init__(self, target=3, maxlen=10):
        self.buf = {}
        self.next = None
        self.target, self.maxlen = target, maxlen
        self.started = False
        self.lock = threading.Lock()
        self.lost = self.late = 0

    def push(self, seq, pcm):
        with self.lock:
            if self.next is not None and seq < self.next:
                if self.started:
                    self.late += 1
                    return
                self.next = seq
            self.buf[seq] = pcm
            if self.next is None:
                self.next = seq
            if len(self.buf) > self.maxlen:          # way behind: skip ahead
                keep = sorted(self.buf)[-self.target:]
                self.buf = {k: self.buf[k] for k in keep}
                self.next = keep[0]

    def pop(self):
        with self.lock:
            if not self.started:
                if len(self.buf) < self.target:
                    return None
                self.started = True
            if self.next is None:
                return None
            pcm = self.buf.pop(self.next, None)
            self.next += 1
            if pcm is None:
                self.lost += 1
                if not self.buf:
                    self.started = False          # dried up: rebuffer
            return pcm


SILENCE = bytes(FRAME_BYTES)


# -- backends -----------------------------------------------------------------------
class _Proc:
    def __init__(self, argv, mode):
        self.p = subprocess.Popen(argv, stdin=subprocess.PIPE if mode == 'w' else subprocess.DEVNULL,
                                  stdout=subprocess.PIPE if mode == 'r' else subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, bufsize=0)

    def read(self):
        buf = b''
        while len(buf) < FRAME_BYTES:
            chunk = self.p.stdout.read(FRAME_BYTES - len(buf))
            if not chunk:
                raise EOFError()
            buf += chunk
        return buf

    def write(self, pcm):
        self.p.stdin.write(pcm)

    def close(self):
        try:
            self.p.kill()
        except OSError:
            pass


class _SD:
    def __init__(self, mode):
        import sounddevice as sd
        cls = sd.RawInputStream if mode == 'r' else sd.RawOutputStream
        self.s = cls(samplerate=RATE, channels=1, dtype='int16', blocksize=FRAME, latency='low')
        self.s.start()

    def read(self):
        data, _ = self.s.read(FRAME)
        return bytes(data)

    def write(self, pcm):
        self.s.write(pcm)

    def close(self):
        try:
            self.s.stop()
            self.s.close()
        except Exception:
            pass


class _Tone:
    """Test backend: the mic plays a 440 Hz tone, the speaker counts frames."""
    played = 0

    def __init__(self, mode):
        self.t = 0
        self.next = time.monotonic()

    def read(self):
        self.next += 0.02
        d = self.next - time.monotonic()
        if d > 0:
            time.sleep(d)
        n = np.arange(self.t, self.t + FRAME)
        self.t += FRAME
        return (np.sin(2 * np.pi * 440 * n / RATE) * 6000).astype('<i2').tobytes()

    def write(self, pcm):
        _Tone.played += 1
        time.sleep(0.02)

    def close(self):
        pass


def _have_sd():
    try:
        import sounddevice  # noqa: F401
        return True
    except Exception:
        return False


def backends():
    out = []
    if _have_sd():
        out.append('sounddevice')
    if shutil.which('parec') and shutil.which('pacat'):
        out.append('pulse')
    if shutil.which('arecord') and shutil.which('aplay'):
        out.append('alsa')
    out.append('tone')
    return out


def open_stream(mode, backend=None):
    backend = backend or os.environ.get('PIKES_AUDIO') or backends()[0]
    fmt = ['--format=s16le', '--rate=%d' % RATE, '--channels=1']
    if backend == 'sounddevice':
        return _SD(mode)
    if backend == 'pulse':
        if mode == 'r':
            return _Proc(['parec', '--latency-msec=20', '--client-name=Pikes'] + fmt, 'r')
        return _Proc(['pacat', '--latency-msec=60', '--client-name=Pikes'] + fmt, 'w')
    if backend == 'alsa':
        argv = ['-q', '-t', 'raw', '-f', 'S16_LE', '-r', str(RATE), '-c', '1', '--buffer-time=60000']
        return _Proc((['arecord'] if mode == 'r' else ['aplay']) + argv, mode)
    return _Tone(mode)


class AudioSession:
    """Mic -> on_frame(encoded) every 20 ms, and play(seq, encoded) -> speaker."""

    def __init__(self, on_frame, backend=None):
        self.on_frame = on_frame
        self.backend = backend or os.environ.get('PIKES_AUDIO') or backends()[0]
        self.jitter = Jitter()
        self.jitters = {}             # more voices, for group calls: src -> Jitter
        self.muted = False
        self.running = False
        self.mic_level = self.spk_level = 0.0
        self.error = ''
        self._mic = self._spk = None

    def start(self):
        self.running = True
        threading.Thread(target=self._capture, daemon=True, name='pikes-mic').start()
        threading.Thread(target=self._playback, daemon=True, name='pikes-spk').start()

    def play(self, seq, data, src=''):
        if src:
            j = self.jitters.get(src)
            if j is None:
                j = self.jitters[src] = Jitter()
        else:
            j = self.jitter
        j.push(seq, ulaw_decode(data))

    def drop(self, src):
        self.jitters.pop(src, None)

    def _next_pcm(self):
        frames = [self.jitter.pop()] + [j.pop() for j in list(self.jitters.values())]
        frames = [f for f in frames if f is not None]
        if not frames:
            return None
        if len(frames) == 1:
            return frames[0]
        mix = np.zeros(FRAME, dtype=np.int32)
        for f in frames:
            mix += np.frombuffer(f, dtype='<i2')
        return np.clip(mix, -32768, 32767).astype('<i2').tobytes()

    def _capture(self):
        try:
            self._mic = open_stream('r', self.backend)
            while self.running:
                pcm = self._mic.read()
                self.mic_level = 0.0 if self.muted else level(pcm)
                self.on_frame(ulaw_encode(SILENCE if self.muted else pcm))
        except Exception as e:
            if self.running:
                self.error = 'microphone: %s' % (e or type(e).__name__)

    def _playback(self):
        try:
            self._spk = open_stream('w', self.backend)
            nxt = time.monotonic()
            while self.running:
                pcm = self._next_pcm()
                if pcm is None:
                    pcm = SILENCE
                self.spk_level = level(pcm)
                if isinstance(self._spk, _Proc):
                    # a pipe to pacat/aplay never blocks for long, so pace it ourselves
                    nxt += 0.02
                    d = nxt - time.monotonic()
                    if d > 0:
                        time.sleep(d)
                    else:
                        nxt = time.monotonic()
                self._spk.write(pcm)
        except Exception as e:
            if self.running:
                self.error = 'speaker: %s' % (e or type(e).__name__)

    def stop(self):
        self.running = False
        for s in (self._mic, self._spk):
            if s:
                s.close()
