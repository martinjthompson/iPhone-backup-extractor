# Notes Extractor

Lists and exports Apple Notes from a local iPhone backup (iOS 10 or later) made
by Finder or iTunes. The backup is only read, never changed. Runs on macOS and
Linux. No third-party packages; nothing to compile.

## Run on a Mac

1. Check for Python 3.9 or later: `python3 --version`. If macOS offers to
   install the Command Line Tools, accept (this is not Xcode), or install Python
   from python.org.
2. In Terminal:

       git clone https://github.com/martinjthompson/iPhone-backup-extractor.git
       cd iPhone-backup-extractor
       python3 run.py

   A page opens in your browser. Later you can double-click
   `Notes Extractor.command` instead; macOS may ask you to approve it first.
3. Pick the backup, unlock it if encrypted, select notes, export.

macOS protects `~/Library/Application Support/MobileSync/Backup`. If access is
refused, either:

- allow Terminal in System Settings > Privacy & Security > Full Disk Access,
  then restart Terminal; or
- copy the backup folder elsewhere in Finder and choose the copy.

## Run on Linux

`python3 run.py`, then enter the folder that holds the backup. Encrypted backups
need OpenSSL's `libcrypto` 1.1 or later.

## Output

A new dated folder each time: `Account/Folder/Title.html` (or `.md`), with
attachments in `Title files/`. `Export report.txt` lists selected notes that
could not be read and attachments that are missing.

## Limits

- Locked notes are listed, not decrypted.
- Drawings and scans are exported as the image or PDF that Notes saved, if present.
- If an attachment's original is absent, the largest preview is exported and reported.
- Attachments in older-format notes (`notes.sqlite`) are not exported.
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

    python3 -m unittest discover tests
    python3 tests/make_backup.py /tmp/sample-backup [PASSWORD]

The first runs the tests, including published AES test vectors against the
system's AES library. The second makes a sample backup to try.

## Layout

- `iphone_extract/backup.py`: finds, unlocks and reads backups. Knows nothing about Notes.
- `iphone_extract/crypto.py`: AES through CommonCrypto (macOS) or libcrypto.
- `iphone_extract/notes/`: database (`store.py`), note format (`body.py`), output
  (`render.py`, `export.py`).
- `iphone_extract/server.py`, `ui.html`: interface.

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

Inferred, not confirmed by a source:
- identifying notes that have no body through `Z_PRIMARYKEY`;
- `ZMARKEDFORDELETION` meaning "marked for deletion" (one secondary source);
- attachments that are folders (packages) being stored as separate files under
  the attachment's name.

## Not tested

- A real iPhone backup, encrypted or not.
- macOS: CommonCrypto, folder permissions, the folder dialog and the `.command` file.
- Backups made on Linux with `idevicebackup2`.
