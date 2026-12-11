#!/usr/bin/env python3
"""Entry point: python3 tgcollect.py <command>. Needs only the Python standard library (3.9+)."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from tgcollect.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
