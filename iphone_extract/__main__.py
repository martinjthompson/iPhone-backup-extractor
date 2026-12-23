"""Start Notes Extractor."""

import argparse

from . import server


def main():
    parser = argparse.ArgumentParser(prog="notes-extractor", description=__doc__)
    parser.add_argument("--no-browser", action="store_true",
                        help="print the address instead of opening a browser")
    server.main(open_browser=not parser.parse_args().no_browser)


if __name__ == "__main__":
    main()
