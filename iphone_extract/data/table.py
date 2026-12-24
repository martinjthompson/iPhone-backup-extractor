"""A list of records with typed columns, and helpers for reading Apple's values."""

import datetime

TEXT, DATE, DURATION, NUMBER = "text", "date", "duration", "number"

_EPOCH = datetime.datetime(2001, 1, 1, tzinfo=datetime.timezone.utc)
_UNIX = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)


class Row:
    """Values in column order, and the backup files that belong to the record.

    Dates are datetimes; one without a time zone is a local time or an all-day date.
    """
    __slots__ = ("values", "files", "group", "sent")

    def __init__(self, values, files=(), group="", sent=False):
        self.values = values
        self.files = files      # (name, domain, path)
        self.group = group      # identifies the conversation of a message
        self.sent = sent        # by the owner of the phone


class Table:
    def __init__(self, title, columns):
        self.title = title
        self.columns = columns  # (name, type)
        self.rows = []
        self.warnings = []

    def select(self, search="", sort=None, down=False):
        """Indexes of the rows containing `search`, ordered by a column number."""
        found = range(len(self.rows))
        if search:
            search = search.casefold()
            found = [i for i in found if any(
                search in str(v).casefold() for v in self.rows[i].values if v is not None)]
        if sort is not None:
            found = sorted(found, key=lambda i: _order(self.rows[i].values[sort]), reverse=down)
        return list(found)


def _order(value):
    if value is None or value == "":
        return 0, 0
    if isinstance(value, datetime.datetime):
        return 1, (value if value.tzinfo else value.replace(tzinfo=datetime.timezone.utc)).timestamp()
    if isinstance(value, (int, float)):
        return 1, value
    return 2, str(value).casefold()


def apple_date(value):
    """Seconds, or nanoseconds as Messages stores since iOS 11, from 2001-01-01 UTC. 0 is no date."""
    try:
        value = float(value or 0)
        if abs(value) > 1e11:
            value /= 1e9
        return _EPOCH + datetime.timedelta(seconds=value) if value else None
    except (TypeError, ValueError, OverflowError):
        return None


def unix_date(value):
    try:
        return _UNIX + datetime.timedelta(seconds=float(value)) if value else None
    except (TypeError, ValueError, OverflowError):
        return None


def text(value):
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return "" if value is None else str(value)


def yes(value):
    return "Yes" if value else ""


def join(*parts, separator=" "):
    return separator.join(p for p in (text(p).strip() for p in parts) if p)
