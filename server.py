#!/usr/bin/env python3
"""Image Factory API entry point.  Run ``python server.py`` after setup.

See README.md for environment variables, endpoints and billing rules.
"""
import sys

from imagefactory.server import main

if __name__ == "__main__":
    sys.exit(main())
