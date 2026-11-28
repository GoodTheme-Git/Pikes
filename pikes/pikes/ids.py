"""Identities. A Pike ID is a fingerprint of an Ed25519 public key, so nobody
hands out IDs and nobody can take yours: whoever holds the key is that ID.

    7QX4-M2KD-91FA-ZP3C   (16 base32 characters = 80 bits of blake2b)
"""
import base64
import hashlib
import json
import os

import nacl.exceptions
import nacl.signing
from nacl.public import SealedBox

B32 = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567'


def pike_id(pub):
    h = hashlib.blake2b(pub, digest_size=10).digest()
    s = base64.b32encode(h).decode()
    return '-'.join(s[i:i + 4] for i in range(0, 16, 4))


def norm_id(s):
    """'pike:7qx4 m2kd-91fa-zp3c' -> '7QX4-M2KD-91FA-ZP3C', or None if it isn't one."""
    if not isinstance(s, str):
        return None
    s = s.strip().upper()
    if s.startswith('PIKE:'):
        s = s[5:]
    s = ''.join(ch for ch in s if ch not in ' -_')
    s = s.replace('0', 'O').replace('1', 'I').replace('8', 'B')   # what people mistype
    if len(s) != 16 or any(ch not in B32 for ch in s):
        return None
    return '-'.join(s[i:i + 4] for i in range(0, 16, 4))


def b64(b):
    return base64.b64encode(b).decode()


def unb64(s):
    return base64.b64decode(s.encode() if isinstance(s, str) else s, validate=True)


class Identity:
    def __init__(self, sk):
        self.sk = sk
        self.vk = sk.verify_key
        self.pub = bytes(self.vk)
        self.id = pike_id(self.pub)
        self.curve = sk.to_curve25519_private_key()

    @classmethod
    def generate(cls):
        return cls(nacl.signing.SigningKey.generate())

    @classmethod
    def load_or_create(cls, path):
        try:
            with open(path, encoding='utf-8') as f:
                d = json.load(f)
            return cls(nacl.signing.SigningKey(bytes.fromhex(d['seed'])))
        except (OSError, ValueError, KeyError):
            pass
        ident = cls.generate()
        os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
        tmp = path + '.tmp'
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump({'seed': bytes(ident.sk).hex(), 'id': ident.id,
                       'note': 'This is your Pikes identity. Anyone with this file IS you on Pikes. Back it up, keep it secret.'}, f)
        os.replace(tmp, path)
        return ident

    def sign(self, data):
        return self.sk.sign(data).signature


def verify(pub, data, sig):
    try:
        nacl.signing.VerifyKey(pub).verify(data, sig)
        return True
    except (nacl.exceptions.BadSignatureError, ValueError, TypeError):
        return False


# -- mail: a message for someone who is offline. A Room stores it; only the
#    recipient can open it, and it proves who sent it. -------------------------
def seal_mail(me, to_pub, obj):
    body = json.dumps(obj, separators=(',', ':')).encode()
    inner = me.pub + me.sk.sign(body)               # 32 pub + 64 sig + body
    box = SealedBox(nacl.signing.VerifyKey(to_pub).to_curve25519_public_key())
    return box.encrypt(inner)


def open_mail(me, blob):
    """-> (sender_pub, obj). Raises ValueError if it is not for us or is forged."""
    try:
        inner = SealedBox(me.curve).decrypt(blob)
        pub = inner[:32]
        body = nacl.signing.VerifyKey(pub).verify(inner[32:])
        return pub, json.loads(body)
    except (nacl.exceptions.CryptoError, ValueError) as e:
        raise ValueError('bad mail: %s' % e)
