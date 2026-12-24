# Notes Extractor

Lists and exports Apple Notes from a local iPhone backup (iOS 10 or later) made
by Finder or iTunes. The backup is only read, never changed. Runs on macOS and
Linux. Managed with [uv](https://docs.astral.sh/uv/); no third-party dependencies.

## Run

1. [Install uv](https://docs.astral.sh/uv/getting-started/installation/):
   `brew install uv`, or

       curl -LsSf https://astral.sh/uv/install.sh | sh

2. In a terminal:

       git clone https://github.com/martinjthompson/iPhone-backup-extractor.git
       cd iPhone-backup-extractor
       uv run notes-extractor

   uv finds or downloads Python 3.9 or later. A page opens in your browser. On a
   Mac, double-clicking `Notes Extractor.command` does the same; macOS may ask
   you to approve it first.
3. Pick the backup, unlock it if encrypted, select notes, export.

### Command line

    uv run notes-extractor backups
    uv run notes-extractor list BACKUP
    uv run notes-extractor export BACKUP -f markdown -o ~/Desktop

`BACKUP` is a backup's folder. Leave it out if the standard macOS folder holds
only one. `list` and `export` can be narrowed with `--folder TEXT`,
`--search TEXT` (titles) and `--note ID`. Formats: `html`, `pdf`, `markdown`,
`enex`. `backups` and `list` accept `--json`. Add `--help` for the rest.

The backup password is prompted for. In scripts, pipe it in with
`--password-stdin`; it is not accepted as an argument, where other users could
see it. `export` exits with 0 if complete, 3 if anything was not exported, 1 on error.

### Reporting a problem

    uv run notes-extractor debug BACKUP --search TITLE

This prints a summary and writes `notes-debug.zip`, holding the database records,
binary data and backup files behind each problem in the matching notes. It is not
encrypted. It leaves out the text of readable notes, but can include attachments
and the body of a damaged note, so look through it before sending it, and do not
post it publicly.

### Mac: access to backups

macOS protects `~/Library/Application Support/MobileSync/Backup`. If access is
refused, either:

- allow Terminal in System Settings > Privacy & Security > Full Disk Access,
  then restart Terminal; or
- copy the backup folder elsewhere in Finder and choose the copy.

### Linux

Enter the folder that holds the backup. Encrypted backups
need OpenSSL's `libcrypto` 1.1 or later.

## Output

A new dated folder each time. `Export report.txt` lists selected notes that
could not be read and attachments that are missing.

| Format | Files | Attachments |
| --- | --- | --- |
| HTML | `Account/Folder/Title.html` | in `Title files/`, linked |
| PDF | `Account/Folder/Title.pdf` (A4) | in `Title files/`; images also shown in the PDF |
| Markdown | `Account/Folder/Title.md` | in `Title files/`, linked |
| ENEX | `Account/Folder.enex`, all the folder's notes | inside the file |

PDF needs Chrome, Chromium, Edge or Brave installed. It is run in the background
with an empty profile, scripts disabled and host names blocked. A note that
cannot be converted is saved as HTML and reported.

## Import into Notes on another iPhone or Mac

Export as ENEX, which carries text, dates and attachments. ENEX is Evernote's
export format; [Apple documents](https://support.apple.com/en-gb/102223) importing it.

- iPhone or iPad: send yourself the `.enex` file (AirDrop, iCloud Drive or
  email), open it in Files or Mail, then Share > Notes.
- Mac: in Notes, File > Import to Notes. Tick "Preserve folder structure on
  import" when choosing a folder. With iCloud, the notes sync to the iPhone.

Notes puts imports in an "Imported Notes" folder. Try one small folder first.

## Limits

- Locked notes are listed, not decrypted.
- Drawings and scans are exported as the image or PDF that Notes saved, if present.
- Without that image, `com.apple.drawing` and `com.apple.drawing.2` drawings are
  redrawn from their strokes as SVG and reported. Shading may differ, and erased
  parts may show. If the strokes cannot be read, the raw data is saved instead.
- If an attachment's original is absent, the largest preview is exported and reported.
- Attachments in older-format notes (`notes.sqlite`) are not exported.
- PDFs name attached files but do not link to them.
- HEIC and TIFF images appear in PDFs only on macOS; the original is always in `Title files/`.
- ENEX: redrawn drawings are SVG, which Notes may not import.
- ENEX: older-format notes become plain text. Apple does not say which
  attachment types, formatting or dates Notes keeps on import.
- Markdown omits underline, colour and superscript.
- HEIC photos are copied unchanged; not every browser displays them.
- iOS 11 and earlier: folder names are not read.

## Privacy

- The page is served on 127.0.0.1 only and needs a random token per run.
- The backup password is not written to disk or logged.
- Decrypted copies of the backup's index and Notes databases exist in a private
  temporary folder (`iphone-extract-…` in `$TMPDIR`) while the program runs, and
  are deleted when it stops. A forced kill or power loss can leave them behind.
- Exported notes are not encrypted.

## Tests

    uv run python -m unittest discover tests
    uv run python tests/make_backup.py /tmp/sample-backup [PASSWORD]

The first runs the tests, including published AES test vectors against the
system's AES library. The second makes a sample backup to try.

## Layout

- `iphone_extract/backup.py`: finds, unlocks and reads backups. Knows nothing about Notes.
- `iphone_extract/crypto.py`: AES through CommonCrypto (macOS) or libcrypto.
- `iphone_extract/notes/`: database (`store.py`), note format (`body.py`), output
  (`render.py`, `enex.py`, `export.py`).
- `iphone_extract/pdf.py`: HTML to PDF through an installed browser.
- `iphone_extract/server.py`, `ui.html`: browser interface.
- `iphone_extract/cli.py`: command line.

Another data type would be a new folder beside `notes/`, using `Backup.find`,
`extract` and `open_database`.

## Basis for the formats

Apple does not document these formats. Checked December 2026 against source code
of [apple_cloud_notes_parser](https://github.com/threeplanetssoftware/apple_cloud_notes_parser)
(July 2026, recognises iOS 26) and
[iphone_backup_decrypt](https://github.com/jsharkey13/iphone_backup_decrypt) (November 2026).

Taken from those sources:
- backup layout, keybag, key derivation and file encryption;
- database columns, and folder and attachment paths;
- note text, styles, tables and galleries. Decoding was also run on the sample
  note bodies published with apple_cloud_notes_parser.

Drawing strokes follow two published descriptions:
[inkterop](https://github.com/cable729/inkterop/blob/HEAD/docs/formats/pencilkit.md)
(July 2026, PencilKit) and [notesutils](https://github.com/dunhamsteve/notesutils)
(2022, older drawings). The PencilKit reader matches sample drawings written by
Apple's framework. That Notes stores its drawings in exactly these forms is inferred.

ENEX output was validated against Evernote's published
[export](http://xml.evernote.com/pub/evernote-export4.dtd) and
[content](http://xml.evernote.com/pub/enml2.dtd) definitions.

Inferred, not confirmed by a source:
- identifying notes that have no body through `Z_PRIMARYKEY`;
- `ZMARKEDFORDELETION` meaning "marked for deletion" (one secondary source);
- attachments that are folders (packages) being stored as separate files under
  the attachment's name.

## Not tested

- A real iPhone backup, encrypted or not.
- Drawings redrawn from a real Notes database.
- Importing the ENEX files into Notes.
- macOS: PDF export, HEIC conversion, CommonCrypto, folder permissions, the folder dialog and the `.command` file.
- Backups made on Linux with `idevicebackup2`.
