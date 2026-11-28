#!/usr/bin/env python3
"""Pikes launcher.

    python3 pikes.py              the desktop app (buddy list, chats, calls)
    python3 pikes.py --background the desktop app, hidden until a call or message
    python3 pikes.py --cli        the same thing in a terminal
    python3 pikes.py room ...     run a Pikes Room (see: pikes.py room --help)
    python3 pikes.py id           print your Pike ID

    --profile DIR   where your identity, buddies and history live (default ~/.pikes)
    --name NAME     your display name     --port N   listen port (default 14115)
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def main():
    argv = sys.argv[1:]
    try:
        import nacl  # noqa: F401
        import numpy  # noqa: F401
    except ImportError as e:
        sys.exit('Pikes needs PyNaCl and numpy:  pip install pynacl numpy   (%s)' % e)
    if argv[:1] == ['room']:
        from pikes.room import main as room
        return room(argv[1:])
    if argv[:1] == ['id']:
        from pikes.ids import Identity
        prof = os.environ.get('PIKES_HOME', '~/.pikes')
        if '--profile' in argv:
            prof = argv[argv.index('--profile') + 1]
        print(Identity.load_or_create(os.path.join(os.path.expanduser(prof), 'identity.json')).id)
        return
    if argv[:1] in (['-h'], ['--help']):
        print(__doc__)
        return
    gui = bool(os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY') or sys.platform in ('win32', 'darwin'))
    if '--cli' in argv or not gui:
        if '--background' in argv:
            sys.exit('--background needs a desktop session (it is what "Start Pikes when I log in" runs).')
        from pikes import service
        prof = os.environ.get('PIKES_HOME', '~/.pikes')
        if '--profile' in argv:
            prof = argv[argv.index('--profile') + 1]
        if service.poke(prof, 'ping'):
            sys.exit('Pikes is already running for %s (maybe in the background). Quit it first, or use '
                     '--profile for a second identity.' % prof)
        from pikes.cli import main as cli
        return cli([a for a in argv if a != '--cli'])
    from pikes.desktop import main as desk
    return desk(argv)


if __name__ == '__main__':
    sys.exit(main())
