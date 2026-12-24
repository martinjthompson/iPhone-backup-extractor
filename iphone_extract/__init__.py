"""Read local iPhone backups and export their contents."""

from importlib import metadata


def version():
    try:
        return metadata.version("notes-extractor")
    except metadata.PackageNotFoundError:
        return "unknown version"
