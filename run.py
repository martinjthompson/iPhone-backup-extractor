#!/usr/bin/env python3
"""Start Notes Extractor."""

import sys

if sys.version_info < (3, 9):
    sys.exit("Python 3.9 or later is needed.")

from iphone_extract.server import main

main(open_browser="--no-browser" not in sys.argv[1:])
