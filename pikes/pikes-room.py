#!/usr/bin/env python3
"""Run a Pikes Room:  python3 pikes-room.py --name "Pikes Peak" [--password X]"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pikes.room import main  # noqa: E402

if __name__ == '__main__':
    sys.exit(main())
