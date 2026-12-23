"""Write notes and their attachments to a new folder."""

import datetime
import os
import re
import unicodedata
import urllib.parse

from ..backup import BackupError
from . import body, render
from .store import OK

FORMATS = {"html": render.Html, "markdown": render.Markdown}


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


def _inside(path, parent):
    path, parent = os.path.realpath(path), os.path.realpath(parent)
    return path == parent or path.startswith(parent.rstrip(os.sep) + os.sep)


def export(backup, store, keys, destination, file_format="html", progress=lambda done, total: None):
    """Export the notes whose keys are given. Returns a summary dict."""
    destination = os.path.abspath(os.path.expanduser(destination))
    if _inside(destination, backup.path):
        raise BackupError("Choose a destination outside the backup folder")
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
    exported, skipped, incomplete = [], [], []
    for index, note in enumerate(notes):
        progress(index, len(notes))
        label = " / ".join([p for p in [note.account] + note.folder if p] + [note.title or "Untitled"])
        if note.status != OK:
            skipped.append((label, note.problem))
            continue
        try:
            folder = _folder(root, folders, names, note)
            problems = _write(backup, store, note, folder, names, FORMATS[file_format])
        except (OSError, BackupError, body.BodyError) as e:
            skipped.append((label, str(e)))
            continue
        exported.append(label)
        incomplete += [(label, p) for p in problems]
    progress(len(notes), len(notes))

    report = os.path.join(root, "Export report.txt")
    with open(report, "w", encoding="utf-8") as f:
        f.write("Backup: %s\nExported: %d\nNot exported: %d\nAttachment problems: %d\n"
                % (backup.path, len(exported), len(skipped), len(incomplete)))
        for heading, items in (("NOT EXPORTED", skipped), ("ATTACHMENT PROBLEMS", incomplete)):
            if items:
                f.write("\n%s\n" % heading)
                f.writelines("- %s: %s\n" % item for item in items)
        if store.warnings:
            f.write("\nWARNINGS\n")
            f.writelines("- %s\n" % w for w in store.warnings)
    return {"folder": root, "exported": len(exported),
            "skipped": [list(s) for s in skipped], "incomplete": [list(i) for i in incomplete]}


def _folder(root, folders, names, note):
    """Output folder for a note: account, then its folder path."""
    path, key = root, ()
    for part in [note.account or "No account"] + (note.folder or ["No folder"]):
        key += (part,)
        if key not in folders:
            folders[key] = os.path.join(path, names.take(path, safe_name(part), [""]))
            os.mkdir(folders[key])
        path = folders[key]
    return path


def _write(backup, store, note, folder, names, renderer):
    stem = names.take(folder, safe_name(note.title), [renderer.extension, " files"])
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
                backup.extract(entry, target)
            except BackupError as e:
                if os.path.exists(target):
                    os.remove(target)
                problems.append("%s: %s" % (name, e))
                placed.append((None, "%s: could not be read" % name, False))
                continue
            placed.append((urllib.parse.quote("/".join([files_name] + parts)), name, is_image))
        return placed

    text = renderer(resolve, place).document(note)
    path = os.path.join(folder, stem + renderer.extension)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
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
