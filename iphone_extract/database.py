"""Reads SQLite tables whose columns vary between iOS versions."""


class Database:
    def __init__(self, db, main=(), report=None):
        """`report` is given (rows read, rows in all) while a table named in `main` is read."""
        self.db = db
        self._main, self._report = main, report
        self.tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    def columns(self, table):
        return {r[1] for r in self.db.execute('PRAGMA table_info("%s")' % table)}

    def rows(self, table, wanted, where="1", args=()):
        """Rows as dicts; columns the table lacks are None. No rows if the table is absent."""
        if table not in self.tables:
            return
        present = {c.lower() for c in self.columns(table)} | {"rowid"}
        selected = [c for c in wanted if c.lower() in present]
        sql = 'SELECT %s FROM "%s" WHERE %s' % (
            ", ".join('"%s"' % c for c in selected) or "NULL", table, where)
        watched = self._report is not None and table in self._main
        total = self.db.execute('SELECT COUNT(*) FROM "%s"' % table).fetchone()[0] if watched else 0
        for index, row in enumerate(self.db.execute(sql, args)):
            if watched and index % 1000 == 0:
                self._report(index, total)
            record = dict.fromkeys(wanted)
            record.update(zip(selected, row))
            yield record
