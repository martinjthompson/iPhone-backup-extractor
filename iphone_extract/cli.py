"""Export Apple Notes and other data from a local iPhone backup.

Without a command, opens the browser interface.
"""

import argparse
import contextlib
import getpass
import json
import os
import signal
import sys
import time
import unicodedata

from . import backup as backups
from . import server, version
from .data import export as data_export
from .data.kinds import BY_KEY, KINDS, Library
from .data.progress import Progress
from .data.recover import DEFAULT, KINDS as RECOVERABLE, LAYOUTS, LIST_FORMATS, NOTE_FORMATS, VERSIONS, Options, Recovery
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
    """The backup at `path`, or the only one found there or in the default folder."""
    root = backups.enter(path) if path else backups.default_root()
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


def _with_backup(args, action):
    chosen = _choose(args.backup)
    password = _password(args.password_stdin) if chosen["encrypted"] else None
    backup = backups.Backup(chosen["path"], password)
    try:
        return action(args, backup)
    finally:
        backup.close()


def _with_notes(args, action):
    def run(args, backup):
        store = NotesStore(backup)
        try:
            for warning in store.warnings:
                print("Warning: " + warning, file=sys.stderr)
            return action(args, backup, store)
        finally:
            store.close()
    return _with_backup(args, run)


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
    found = backups.find_backups(backups.enter(args.root) if args.root else backups.default_root())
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


@contextlib.contextmanager
def _progress():
    """A function that shows progress on one line of a terminal, at most ten times a second."""
    show, last = sys.stderr.isatty(), 0

    def progress(done, total):
        nonlocal last
        if show and (done == total or time.monotonic() - last > 0.1):
            last = time.monotonic()
            print("\rExporting %d of %d" % (done, total), end="", file=sys.stderr, flush=True)

    try:
        yield progress
    finally:
        if show:
            print(file=sys.stderr)


@contextlib.contextmanager
def _sections():
    """Progress of a check or a recovery, shown on one line of a terminal every three seconds."""
    show, last = sys.stderr.isatty(), time.monotonic()

    def report(progress):
        nonlocal last
        if show and time.monotonic() - last >= 3:
            last = time.monotonic()
            print("\r\x1b[K%s; %s" % (progress.section_text(), progress.overall_text()),
                  end="", file=sys.stderr, flush=True)

    try:
        yield Progress(report)
    finally:
        if show:
            print("\r\x1b[K", end="", file=sys.stderr, flush=True)


def _export(args, backup, store):
    notes = _select(args, store)
    if not notes:
        raise backups.BackupError("No notes match")
    with _progress() as progress:
        result = notes_export.export(backup, store, [n.key for n in notes], args.output,
                                     args.format, progress)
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


def _data(args, backup):
    library = Library(backup)
    listed = []
    for kind in library.kinds():
        table = library.table(kind["key"]) if kind["present"] else None
        listed.append({"kind": kind["key"], "title": kind["title"], "present": kind["present"],
                       "entries": len(table.rows) if table else 0,
                       "warnings": table.warnings if table else []})
    if args.json:
        print(json.dumps(listed, indent=2))
        return 0
    for k in listed:
        note = "" if k["present"] else "not in this backup"
        if not k["present"] and BY_KEY[k["kind"]].encrypted_only and not backup.encrypted:
            note += "; only encrypted backups include it"
        print("%-17s %7s  %s" % (k["kind"], k["entries"] if k["present"] else "-", note))
        for warning in k["warnings"]:
            print("Warning: %s: %s" % (k["title"], _printable(warning)), file=sys.stderr)
    print("%-17s %7d" % ("files", sum(n for _, n in backup.domains())))
    return 0


def _dump(args, backup):
    kinds = list(dict.fromkeys(args.kind or ()))
    if "files" in kinds and len(kinds) > 1:
        raise backups.BackupError("Export files separately from the other kinds")
    if (args.domain or args.path) and kinds != ["files"]:
        raise backups.BackupError("--domain and --path need --kind files")
    if args.path and not args.domain:
        raise backups.BackupError("--path needs --domain")
    with _progress() as progress:
        if kinds == ["files"]:
            entries = backup.files(args.domain or "", (args.path or "").strip("/"))
            if not entries:
                raise backups.BackupError("No files match")
            result = data_export.files(backup, entries, args.output, progress)
        else:
            library = Library(backup)
            kinds = kinds or [k["key"] for k in library.kinds() if k["present"]]
            result = data_export.tables(backup, [(library.table(k), None) for k in kinds], args.output,
                                        args.format, not args.no_files, progress)
    for label, problem in result["incomplete"]:
        print(_printable("Problem: %s: %s" % (label, problem)), file=sys.stderr)
    if kinds == ["files"]:
        print("Exported %d files" % result["files"], file=sys.stderr)
    else:
        print("Exported %d entries and %d files" % (result["exported"], result["files"]), file=sys.stderr)
    print(result["folder"])
    return EXIT_INCOMPLETE if result["incomplete"] else 0


def _recover(args, backup, store):
    recovery = Recovery(backup, store, Library(backup), args.output, Options(
        args.layout, args.since, args.until, args.versions, not args.no_live, args.jpeg,
        args.format, args.list_format))
    kinds = args.kind or list(RECOVERABLE)
    if args.dry_run:
        with _sections() as progress:
            plan = recovery.plan(kinds, progress)
        for kind, n in plan["kinds"].items():
            print("%-12s %7d to recover (%.1f MB), %d already recovered, %d not in the backup or unreadable"
                  % (kind, n["new"], n["bytes"] / 1e6, n["done"], n["unavailable"]))
        print("Free space: %.1f GB" % (plan["free"] / 1e9))
        return 0
    with _sections() as progress:
        result = recovery.run(kinds, progress)
    for kind, n in result["counts"].items():
        print("%s: %d recovered, %d already recovered" % (RECOVERABLE[kind], n["recovered"], n["unchanged"]),
              file=sys.stderr)
    if result["shared"]:
        print("%d files have the same content as another and are stored once, which saves %.1f MB; "
              "see Recovery report.txt" % (result["shared"], result["shared_bytes"] / 1e6), file=sys.stderr)
    for heading, items in (("Failed", result["failed"]), ("Problem", result["problems"])):
        for label, problem in items:
            print(_printable("%s: %s: %s" % (heading, label, problem)), file=sys.stderr)
    if result["unavailable"]:
        print("%d items are not in the backup or cannot be read; see Recovery report.txt"
              % len(result["unavailable"]), file=sys.stderr)
    print(result["folder"])
    return EXIT_INCOMPLETE if result["failed"] or result["problems"] or result["unavailable"] else 0


def _parser():
    parser = argparse.ArgumentParser(prog="notes-extractor", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--version", action="version", version="%(prog)s " + version())
    parser.add_argument("--no-browser", action="store_true",
                        help="with no command: print the address instead of opening a browser")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")

    p = commands.add_parser("backups", help="list backups")
    p.add_argument("root", nargs="?", help="folder to look in (default: ./BACKUP or the standard macOS folder)")
    p.add_argument("--json", action="store_true", help="print JSON")

    opened = argparse.ArgumentParser(add_help=False)
    opened.add_argument("backup", nargs="?",
                        help="backup folder (default: the only backup in ./BACKUP or the standard macOS folder)")
    opened.add_argument("--password-stdin", action="store_true",
                        help="read the backup password from standard input instead of prompting")
    source = argparse.ArgumentParser(add_help=False, parents=[opened])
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

    p = commands.add_parser("data", parents=[opened], help="list the other kinds of data, with counts")
    p.add_argument("--json", action="store_true", help="print JSON")

    p = commands.add_parser("dump", parents=[opened], help="export other data, or any files",
                            description="Prints the new export folder's path. Exit status: 0 complete, "
                                        "3 some files or data not exported, 1 error.")
    p.add_argument("--kind", action="append", choices=[k.key for k in KINDS] + ["files"], metavar="KIND",
                   help="only this kind, as 'data' shows it; repeatable (default: all except files)")
    p.add_argument("-f", "--format", choices=data_export.FORMATS, default="csv", help="default: %(default)s")
    p.add_argument("--no-files", action="store_true", help="leave out photos, attachments and recordings")
    p.add_argument("--domain", help="with --kind files: only this domain, such as CameraRollDomain")
    p.add_argument("--path", help="with --domain: only this file or folder")
    p.add_argument("-o", "--output", metavar="FOLDER", default="~/iPhone Notes",
                   help="where to create the export folder (default: %(default)s)")

    p = commands.add_parser("recover", parents=[opened],
                            help="recover photos, notes, messages and so on to one folder",
                            description="Skips what is already in the folder and unchanged. Exit status: "
                                        "0 complete, 3 some items not recovered, 1 error.")
    p.add_argument("--kind", action="append", choices=list(RECOVERABLE), metavar="KIND",
                   help="only this kind: %s; repeatable (default: all)" % ", ".join(RECOVERABLE))
    p.add_argument("--from", dest="since", metavar="DATE", default="", help="only from this day, as YYYY-MM-DD")
    p.add_argument("--to", dest="until", metavar="DATE", default="", help="only up to and including this day")
    p.add_argument("--layout", choices=LAYOUTS, default="together",
                   help="all files together, or folders by type or by year and month; default: %(default)s")
    p.add_argument("--versions", choices=VERSIONS, default="both",
                   help="of edited photos and videos; default: %(default)s")
    p.add_argument("--no-live", action="store_true", help="leave out the videos of Live Photos")
    p.add_argument("--jpeg", action="store_true", help="add JPEG copies of HEIC photos (macOS only)")
    p.add_argument("-f", "--format", choices=NOTE_FORMATS, default="html", help="for notes; default: %(default)s")
    p.add_argument("--list-format", choices=LIST_FORMATS, default="html",
                   help="for messages, WhatsApp and contacts; html is one page with every "
                        "conversation, and gives contacts as CSV; default: %(default)s")
    p.add_argument("-o", "--output", metavar="FOLDER", default=DEFAULT, help="default: %(default)s")
    p.add_argument("-n", "--dry-run", action="store_true", help="only show what would be recovered")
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
    if args.command == "recover":
        return _with_notes(args, _recover)
    if args.command == "data":
        return _with_backup(args, _data)
    if args.command == "dump":
        return _with_backup(args, _dump)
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
