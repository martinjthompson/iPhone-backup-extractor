"""Write notes and their attachments to a new folder."""

import datetime
import os
import pathlib
import re
import unicodedata
import urllib.parse

from .. import pdf, version
from ..backup import BackupError
from . import body, enex, render
from .store import OK

PAGES = {"html": render.Html, "markdown": render.Markdown, "pdf": render.Pdf}
FORMATS = list(PAGES) + ["enex"]


def safe_name(text, fallback="Untitled", limit=80):
    """A readable file name valid on macOS, Linux and Windows file systems."""
    text = unicodedata.normalize("NFC", text or "")
    text = "".join(" " if unicodedata.category(c) in ("Cc", "Cs", "Zl", "Zp") else c for c in text)
    text = re.sub(r'[/\\:*?"<>|]', "-", text)
    text = re.sub(r"\s+", " ", text).strip(" .")[:limit]
    while len(text.encode("utf-8")) > 180:
        text = text[:-1]
    return text.strip(" .") or fallback


class _Names:
    """Allocates unique names in each output folder, ignoring case."""

    def __init__(self):
        self._used = {}

    def take(self, folder, stem, suffixes):
        used = self._used.setdefault(folder, set())
        n = 1
        while True:
            candidate = stem if n == 1 else "%s (%d)" % (stem, n)
            names = {unicodedata.normalize("NFC", candidate + s).casefold() for s in suffixes}
            if not names & used:
                used |= names
                return candidate
            n += 1


def is_inside(path, parent):
    path, parent = os.path.realpath(path), os.path.realpath(parent)
    return path == parent or path.startswith(parent.rstrip(os.sep) + os.sep)


def export(backup, store, keys, destination, file_format="html", progress=lambda done, total: None):
    """Export the notes whose keys are given. Returns a summary dict."""
    destination = os.path.abspath(os.path.expanduser(destination))
    if is_inside(destination, backup.path):
        raise BackupError("Choose a destination outside the backup folder")
    if file_format not in FORMATS:
        raise BackupError("Unknown format: %s" % file_format)
    browser = None
    if file_format == "pdf":
        browser = pdf.find_browser()
        if browser is None:
            raise BackupError("PDF export needs Chrome, Chromium, Edge or Brave to be installed. "
                              "Otherwise, export as HTML and print to PDF from any browser.")
    keys = set(keys)
    notes = [n for n in store.notes if n.key in keys]
    stamp = datetime.datetime.now().strftime("Notes export %Y-%m-%d %H.%M.%S")
    names = _Names()
    try:
        os.makedirs(destination, exist_ok=True)
        root = os.path.join(destination, stamp)
        os.mkdir(root)
    except OSError as e:
        raise BackupError("Cannot create the export folder: %s" % e)

    folders = {}
    if file_format == "enex":
        tool = enex.Writer(store)
    else:
        tool = pdf.Printer(browser) if browser else None

    def write(note):
        parts = [note.account or "No account"] + (note.folder or ["No folder"])
        if file_format == "enex":
            return tool.add(note, _enex_path(root, folders, names, parts))
        return _write(store, note, _folder(root, folders, names, parts), names,
                      PAGES[file_format], tool)

    try:
        exported, skipped, incomplete = _export_notes(notes, write, progress)
    finally:
        if tool:
            tool.close()

    report = os.path.join(root, "Export report.txt")
    with open(report, "w", encoding="utf-8") as f:
        f.write("Notes Extractor %s\nBackup: %s\nExported: %d\nNot exported: %d\nProblems: %d\n"
                % (version(), backup.path, len(exported), len(skipped), len(incomplete)))
        for heading, items in (("NOT EXPORTED", skipped), ("PROBLEMS", incomplete)):
            if items:
                f.write("\n%s\n" % heading)
                f.writelines("- %s: %s\n" % item for item in items)
        if store.warnings:
            f.write("\nWARNINGS\n")
            f.writelines("- %s\n" % w for w in store.warnings)
    return {"folder": root, "exported": len(exported),
            "skipped": [list(s) for s in skipped], "incomplete": [list(i) for i in incomplete]}


def _export_notes(notes, write, progress):
    exported, skipped, incomplete = [], [], []
    for index, note in enumerate(notes):
        progress(index, len(notes))
        label = " / ".join([p for p in [note.account] + note.folder if p] + [note.title or "Untitled"])
        if note.status != OK:
            skipped.append((label, note.problem))
            continue
        try:
            problems = write(note)
        except (OSError, BackupError, body.BodyError) as e:
            skipped.append((label, str(e)))
            continue
        exported.append(label)
        incomplete += [(label, p) for p in problems]
    progress(len(notes), len(notes))
    return exported, skipped, incomplete


def _enex_path(root, folders, names, parts):
    key = ("enex",), tuple(parts)
    if key not in folders:
        parent = _folder(root, folders, names, parts[:-1])
        folders[key] = os.path.join(
            parent, names.take(parent, safe_name(parts[-1]), [".enex"]) + ".enex")
    return folders[key]


def _folder(root, folders, names, parts):
    """Output folder for an account name followed by a folder path."""
    path, key = root, ()
    for part in parts:
        key += (part,)
        if key not in folders:
            folders[key] = os.path.join(path, names.take(path, safe_name(part), [""]))
            os.mkdir(folders[key])
        path = folders[key]
    return path


def write_note(store, note, folder, stem, renderer, printer=None):
    """Write one note to an empty folder under a given name. Returns its problems."""
    class Fixed(_Names):
        def take(self, where, name, suffixes):
            return stem if where == folder else super().take(where, name, suffixes)
    try:
        return _write(store, note, folder, Fixed(), renderer, printer)
    except OSError as e:
        raise BackupError(str(e))


def _write(store, note, folder, names, renderer, printer):
    stem = names.take(folder, safe_name(note.title), [renderer.extension, ".html", " files"])
    files_name = stem + " files"
    files_dir = os.path.join(folder, files_name)
    problems = []
    if note.html is not None and "cid:" in note.html:
        problems.append("attachments in older-format notes are not exported")

    def resolve(identifier, uti):
        attachment = store.attachment(identifier, uti)
        if attachment.problem:
            problems.append(attachment.problem)
        return attachment

    def place(attachment):
        placed = []
        for name, entry, is_image in attachment.files:
            parts = [safe_name(p, "file") for p in name.split("/")]
            if len(parts) == 1:
                base, dot, ext = parts[0].rpartition(".")
                base, ext = (base, dot + ext) if base else (parts[0], "")
                parts = [names.take(files_dir, base, [ext]) + ext]
            target = os.path.join(files_dir, *parts)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            try:
                store.save(entry, target)
            except BackupError as e:
                if os.path.exists(target):
                    os.remove(target)
                problems.append("%s: %s" % (name, e))
                placed.append((None, "%s: could not be read" % name, False))
                continue
            href = urllib.parse.quote("/".join([files_name] + parts))
            if printer and is_image:
                shown = printer.displayable(target)
                is_image = shown is not None
                href = pathlib.Path(shown).as_uri() if shown else href
            placed.append((href, name, is_image))
        return placed

    text = renderer(resolve, place).document(note)
    path = os.path.join(folder, stem + renderer.extension)
    page = os.path.join(folder, stem + ".html") if printer else path
    with open(page, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    if printer:
        try:
            printer.write(page, path)
            os.remove(page)
        except pdf.PdfError as e:
            path = page
            problems.append("saved as HTML because PDF conversion failed: %s" % e)
    if note.modified:
        try:
            os.utime(path, (note.modified.timestamp(),) * 2)
        except (OSError, OverflowError, ValueError):
            pass
    return problems


def preview(store, note):
    """HTML for on-screen display; attachments appear by name only."""
    def place(attachment):
        return [(None, name, False) for name, _, _ in attachment.files]
    return render.Html(store.attachment, place).document(note)
