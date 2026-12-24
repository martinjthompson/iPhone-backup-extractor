"""Export Apple Notes from a local iPhone backup.

Without a command, opens the browser interface.
"""

import argparse
import getpass
import json
import os
import signal
import sys
import unicodedata

from . import backup as backups
from . import server, version
from .notes import debug, export as notes_export
from .notes.store import OK, NotesStore

EXIT_ERROR, EXIT_INCOMPLETE = 1, 3

_ACCESS_HINT = ("Allow your terminal under System Settings > Privacy & Security > Full Disk Access "
                "and restart it, or copy the backup elsewhere in Finder and give that path.")


def _printable(text):
    """Text without control characters, which could otherwise drive the terminal."""
    return "".join(" " if unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp") and c != "\u200d"
                   else c for c in text)


def _choose(path):
    """The backup at `path`, or the only one found there or in the standard folder."""
    root = path or backups.DEFAULT_ROOT
    found = backups.find_backups(root)
    if not found:
        raise backups.BackupError("No backups in %s" % root)
    if len(found) > 1:
        raise backups.BackupError("Several backups found; give the path of one:\n" + "\n".join(
            "  %s  (%s, %s)" % (b["path"], _printable(b["name"]), (b["date"] or "no date")[:10])
            for b in found))
    if found[0]["problem"]:
        raise backups.BackupError("%s: %s" % (found[0]["path"], found[0]["problem"]))
    return found[0]


def _password(from_stdin):
    if from_stdin:
        return sys.stdin.readline().rstrip("\r\n")
    if not sys.stdin.isatty():
        raise backups.BackupError("This backup is encrypted; use --password-stdin to pipe the password")
    return getpass.getpass("Backup password: ")


def _with_notes(args, action):
    chosen = _choose(args.backup)
    password = _password(args.password_stdin) if chosen["encrypted"] else None
    backup = backups.Backup(chosen["path"], password)
    try:
        store = NotesStore(backup)
        try:
            for warning in store.warnings:
                print("Warning: " + warning, file=sys.stderr)
            return action(args, backup, store)
        finally:
            store.close()
    finally:
        backup.close()


def _place(note):
    return " / ".join(p for p in [note.account] + note.folder if p)


def _select(args, store):
    """Notes matching every filter given."""
    keys = set(args.note or ())
    unknown = keys - {n.key for n in store.notes}
    if unknown:
        raise backups.BackupError("No such note: %s" % ", ".join(sorted(unknown)))
    folder, search = (args.folder or "").casefold(), (args.search or "").casefold()
    return [n for n in store.notes
            if (not keys or n.key in keys)
            and folder in _place(n).casefold() and search in n.title.casefold()]


def _backups(args):
    found = backups.find_backups(args.root or backups.DEFAULT_ROOT)
    if args.json:
        print(json.dumps(found, indent=2))
        return 0
    if not found:
        print("No backups found", file=sys.stderr)
    for b in found:
        details = [(b["date"] or "no date")[:16].replace("T", " "),
                   "iOS " + b["ios"] if b["ios"] else "",
                   "encrypted" if b["encrypted"] else "not encrypted", b["problem"]]
        print("%s\n  %s\n  %s" % (_printable(b["name"]), b["path"], ", ".join(filter(None, details))))
    return 0


def _list(args, backup, store):
    notes = sorted(_select(args, store), key=lambda n: n.modified.timestamp() if n.modified else 0,
                   reverse=True)
    if args.json:
        print(json.dumps([{
            "id": n.key, "title": n.title, "account": n.account, "folder": n.folder,
            "created": n.created.isoformat() if n.created else None,
            "modified": n.modified.isoformat() if n.modified else None,
            "pinned": n.pinned, "marked_for_deletion": n.deleting,
            "status": n.status, "problem": n.problem} for n in notes], indent=2))
        return 0
    for n in notes:
        date = n.modified.astimezone().strftime("%Y-%m-%d %H:%M") if n.modified else "-"
        line = "%-7s %-16s  %s  [%s]" % (n.key, date, n.title or "Untitled", _place(n))
        print(_printable(line + ("  (%s)" % n.status if n.status != OK else "")))
    unread = sum(n.status != OK for n in notes)
    print("%d notes, %d cannot be read" % (len(notes), unread), file=sys.stderr)
    return 0


def _export(args, backup, store):
    notes = _select(args, store)
    if not notes:
        raise backups.BackupError("No notes match")
    show = sys.stderr.isatty()

    def progress(done, total):
        if show:
            print("\rExporting %d of %d" % (done, total), end="", file=sys.stderr, flush=True)

    try:
        result = notes_export.export(backup, store, [n.key for n in notes], args.output,
                                     args.format, progress)
    finally:
        if show:
            print(file=sys.stderr)
    for heading, items in (("Not exported", result["skipped"]), ("Problem", result["incomplete"])):
        for label, problem in items:
            print(_printable("%s: %s: %s" % (heading, label, problem)), file=sys.stderr)
    print("Exported %d of %d notes" % (result["exported"], len(notes)), file=sys.stderr)
    print(result["folder"])
    return EXIT_INCOMPLETE if result["skipped"] or result["incomplete"] else 0


def _debug(args, backup, store):
    target = os.path.abspath(os.path.expanduser(args.output))
    if notes_export.is_inside(target, backup.path):
        raise backups.BackupError("Choose a destination outside the backup folder")
    found = debug.write(backup, store, _select(args, store), backups.describe(backup.path), target)
    print("Notes Extractor %s" % version())
    for note in found:
        print("%s  %s" % (note["id"], _printable(note["problem"] or " / ".join(note["folder"]))))
        for a in note["attachments"]:
            print("  %s: %s" % (_printable(a["type"]), _printable(a["problem"])))
            for row in a["record"]:
                for column, value in sorted(row.items()):
                    if isinstance(value, dict):
                        print("    %s: %d bytes, starts %s" % (column, value["bytes"], value["starts"]))
            for f in a["files"]:
                print("    file: %s (%s)" % (_printable(f["path"]), f.get("error") or "%d bytes" % f["bytes"]))
    if not found:
        os.remove(target)
        print("No problems found in the selected notes", file=sys.stderr)
        return 0
    print("\nWrote %s\nIt contains the affected attachments and their records, unencrypted. "
          "Look through it before sending it to anyone." % target, file=sys.stderr)
    return 0


def _parser():
    parser = argparse.ArgumentParser(prog="notes-extractor", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--version", action="version", version="%(prog)s " + version())
    parser.add_argument("--no-browser", action="store_true",
                        help="with no command: print the address instead of opening a browser")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")

    p = commands.add_parser("backups", help="list backups")
    p.add_argument("root", nargs="?", help="folder to look in (default: the standard macOS folder)")
    p.add_argument("--json", action="store_true", help="print JSON")

    source = argparse.ArgumentParser(add_help=False)
    source.add_argument("backup", nargs="?",
                        help="backup folder (default: the only backup in the standard macOS folder)")
    source.add_argument("--password-stdin", action="store_true",
                        help="read the backup password from standard input instead of prompting")
    source.add_argument("--note", metavar="ID", action="append",
                        help="only this note, by the ID that 'list' shows; repeatable")
    source.add_argument("--folder", metavar="TEXT", help="only notes whose account or folder contains TEXT")
    source.add_argument("--search", metavar="TEXT", help="only notes whose title contains TEXT")

    p = commands.add_parser("list", parents=[source], help="list notes")
    p.add_argument("--json", action="store_true", help="print JSON")

    p = commands.add_parser("export", parents=[source], help="export notes",
                            description="Prints the new export folder's path. Exit status: 0 complete, "
                                        "3 some notes or attachments not exported, 1 error.")
    p.add_argument("-o", "--output", metavar="FOLDER", default="~/iPhone Notes",
                   help="where to create the export folder (default: %(default)s)")
    p.add_argument("-f", "--format", choices=notes_export.FORMATS, default="html",
                   help="default: %(default)s")

    p = commands.add_parser("debug", parents=[source],
                            help="collect data on notes and attachments that have problems",
                            description="Writes a zip with the records and files behind each problem.")
    p.add_argument("-o", "--output", metavar="ZIP", default="notes-debug.zip",
                   help="file to create (default: %(default)s)")
    return parser


def _run(args):
    if args.command == "backups":
        return _backups(args)
    if args.command == "list":
        return _with_notes(args, _list)
    if args.command == "export":
        return _with_notes(args, _export)
    if args.command == "debug":
        return _with_notes(args, _debug)
    server.main(open_browser=not args.no_browser)
    return 0


def main(argv=None):
    args = _parser().parse_args(argv)

    def stop(*_):
        raise KeyboardInterrupt

    # Unwind normally so that decrypted temporary files are removed.
    for name in ("SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), stop)
    try:
        status = _run(args)
        sys.stdout.flush()
        return status
    except backups.BackupError as e:
        print("Error: %s" % e, file=sys.stderr)
        if isinstance(e, backups.AccessDenied) and sys.platform == "darwin":
            print(_ACCESS_HINT, file=sys.stderr)
        return EXIT_ERROR
    except BrokenPipeError:
        # The reader, such as `head`, closed the pipe.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return EXIT_ERROR
    except KeyboardInterrupt:
        return 130
