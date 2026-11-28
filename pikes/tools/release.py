#!/usr/bin/env python3
"""Publish a Pikes update.

    python3 tools/release.py 1.2 --notes "what changed"

1. sets __version__ in pikes/__init__.py
2. builds dist/release/pikes-1.2.zip and a manifest signed with your release
   key (~/.pikes-release/release_key.json; never put that file in the zip,
   share it, or lose it)
3. copies dist/release/pikes-1.2.zip to dist/pikes.zip for fresh installs, and rebuilds dist/Pikes.cip
4. drops the release into your own profile (~/.pikes/updates), so your
   running Pikes starts handing it to buddies the next time it starts

From there it spreads by itself: any buddy who connects to you, or to anyone
who already has it, gets it. A Room started with `--updates dist/release`
hands it out too, and so does any web server serving dist/release/.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import nacl.signing  # noqa: E402

from pikes import update  # noqa: E402

KEY = os.path.expanduser('~/.pikes-release/release_key.json')
SKIP_DIRS = {'__pycache__', '.pikes-update', 'dist', '.git'}


def files():
    out = []
    for a in update.ALLOWED:
        p = os.path.join(ROOT, a)
        if a.endswith('/'):
            for d, dirs, fs in os.walk(p):
                dirs[:] = sorted(x for x in dirs if x not in SKIP_DIRS)
                for f in sorted(fs):
                    if not f.endswith(('.pyc', '.zip', '.tmp')):
                        out.append(os.path.relpath(os.path.join(d, f), ROOT).replace(os.sep, '/'))
        elif os.path.isfile(p):
            out.append(a)
    return out


def main():
    ap = argparse.ArgumentParser(prog='release')
    ap.add_argument('version')
    ap.add_argument('--notes', default='')
    ap.add_argument('--profile', default='~/.pikes', help='your Pikes profile, which will seed the update')
    a = ap.parse_args()
    if not re.fullmatch(r'\d+(\.\d+)+', a.version):
        sys.exit('version must look like 1.2 or 1.2.3')
    with open(KEY) as f:
        k = json.load(f)
    sk = nacl.signing.SigningKey(bytes.fromhex(k['seed']))
    pub = update.b64(bytes(sk.verify_key))
    if pub not in update.RELEASE_KEYS:
        sys.exit('%s is not in RELEASE_KEYS in pikes/update.py, so nobody would accept this release' % pub)

    init = os.path.join(ROOT, 'pikes', '__init__.py')
    src = open(init, encoding='utf-8').read()
    old = re.search(r"__version__ = '([^']+)'", src).group(1)
    if not update.newer(a.version, old):
        print('note: %s is not newer than the current %s; only newer versions get installed' % (a.version, old))
    with open(init, 'w', encoding='utf-8') as f:
        f.write(re.sub(r"__version__ = '[^']+'", "__version__ = '%s'" % a.version, src))

    rel = os.path.join(ROOT, 'dist', 'release')
    os.makedirs(rel, exist_ok=True)
    name = 'pikes-%s.zip' % a.version
    zpath = os.path.join(rel, name)
    with zipfile.ZipFile(zpath, 'w', zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for f in files():
            z.write(os.path.join(ROOT, f), update.TOP + f)
    blob = open(zpath, 'rb').read()
    if len(blob) > update.MAX_ZIP:
        sys.exit('release is %d bytes; the limit is %d' % (len(blob), update.MAX_ZIP))
    m = update.sign_manifest({'pikes_update': 1, 'version': a.version, 'file': name, 'size': len(blob),
                              'sha256': hashlib.sha256(blob).hexdigest(), 'date': int(time.time()),
                              'notes': a.notes}, sk)
    assert update.check_blob(m, blob)
    for old_zip in os.listdir(rel):
        if old_zip.endswith('.zip') and old_zip != name:
            os.remove(os.path.join(rel, old_zip))
    tmp = os.path.join(rel, 'manifest.json.tmp')
    with open(tmp, 'w') as f:
        json.dump(m, f, indent=1)
    os.replace(tmp, os.path.join(rel, 'manifest.json'))
    shutil.copy2(zpath, os.path.join(ROOT, 'dist', 'pikes.zip'))

    seed = os.path.join(os.path.expanduser(a.profile), 'updates')
    os.makedirs(seed, exist_ok=True)
    shutil.copy2(zpath, os.path.join(seed, 'release.zip'))
    with open(os.path.join(seed, 'manifest.json'), 'w') as f:
        json.dump(m, f)

    subprocess.call([sys.executable, os.path.join(ROOT, 'tools', 'build_cos.py')])
    print('Pikes %s released (%d KB, %d files)' % (a.version, len(blob) // 1024, len(files())))
    print('  %s' % zpath)
    print('  dist/pikes.zip           for fresh installs')
    print('  %s   your Pikes hands it out after its next start' % seed)


if __name__ == '__main__':
    main()
