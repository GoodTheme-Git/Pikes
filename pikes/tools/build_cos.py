#!/usr/bin/env python3
"""Build dist/Pikes.cip: the Pikes app for COS Aurora 4.0 and COS Neptune 3.x.

The package carries Pikes.nepapp (installed to home/.neptune/apps/) and the
Pikes engine (installed to home/.neptune/packages/Pikes/files/pikes/).
Install it in COS from APPS > Install Package..., or by opening the file.
"""
import json
import os
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
import sys
sys.path.insert(0, ROOT)
from pikes import __version__  # noqa: E402

README = """Pikes %s for COS
==================

Peer-to-peer calls and texts. No central server: Pikes finds people on your
network, on your Tailscale tailnet, by address, or through a Pikes Room that
anyone can host (you can host one from Pikes Home with one click).

  * Your Pike ID is on Pikes Home. Give it to people so they can add you.
  * Texts are end-to-end encrypted. If your buddy is offline, the text waits
    in a Room (sealed so only they can open it) or in your outbox.
  * Calls: 16 kHz voice, straight between the two computers when possible.
  * Phone Link lets COS Aurora Mobile (or any phone browser) use your Pikes.
  * Pikes keeps running after you close its window, so you stay online;
    new messages show up as balloons.

Your identity, buddies and history live in home/.neptune/pikes/.
The identity file IS you on Pikes: back it up and keep it private.

Needs PyNaCl and numpy (pip install pynacl numpy). Calls use PulseAudio/PipeWire
(parec/pacat) or ALSA (arecord/aplay), or the sounddevice module if installed.
""" % __version__


def main():
    os.makedirs(os.path.join(ROOT, 'dist'), exist_ok=True)
    out = os.path.join(ROOT, 'dist', 'Pikes.cip')
    manifest = {
        'format': 'cip/1', 'name': 'Pikes', 'title': 'Pikes', 'version': __version__, 'author': 'Pikes',
        'description': 'Peer-to-peer calls and texts with no central server, on the CEAP engine. '
                       'For COS Aurora 4.0 and COS Neptune 3.1.',
        'requires_cos': '3.1', 'readme': 'README.txt', 'apps': ['Pikes.nepapp'],
    }
    with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as z:
        z.writestr('package.json', json.dumps(manifest, indent=2))
        z.writestr('README.txt', README)
        z.write(os.path.join(ROOT, 'cos', 'Pikes.nepapp'), 'Pikes.nepapp')
        for dirpath, _dirs, files in os.walk(os.path.join(ROOT, 'pikes')):
            if '__pycache__' in dirpath:
                continue
            for f in sorted(files):
                if f.endswith(('.py', '.html')):
                    full = os.path.join(dirpath, f)
                    z.write(full, os.path.relpath(full, ROOT).replace(os.sep, '/'))
    print('wrote', out)


if __name__ == '__main__':
    main()
