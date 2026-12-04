"""Local observations grouped by a complete search scope."""
import json
import sqlite3
from contextlib import closing

from .client import utc
from .listings import Search

SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY,
    scope TEXT NOT NULL,
    observed_utc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS snapshots_scope ON snapshots (scope, id);
CREATE TABLE IF NOT EXISTS observations (
    snapshot_id INTEGER NOT NULL REFERENCES snapshots(id),
    listing_id INTEGER NOT NULL,
    row_json TEXT NOT NULL,
    PRIMARY KEY (snapshot_id, listing_id)
);
CREATE INDEX IF NOT EXISTS observations_listing ON observations (listing_id, snapshot_id);
"""


def save(path, query: Search, items):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    scope = json.dumps(vars(query), sort_keys=True)
    observed = utc()
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(SCHEMA)
        snapshot_id = db.execute(
            "INSERT INTO snapshots(scope, observed_utc) VALUES (?, ?)", (scope, observed)
        ).lastrowid
        db.executemany("INSERT INTO observations VALUES (?, ?, ?)", (
            (snapshot_id, row["id"], json.dumps(row, ensure_ascii=False)) for row in items
        ))
    return {"snapshot_id": snapshot_id, "observed_utc": observed, "count": len(items)}


def open_read(path):
    return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)


def diff(path, snapshot_id):
    if not path.is_file():
        return None
    with closing(open_read(path)) as db:
        db.execute("BEGIN")
        if snapshot_id is None:
            latest = db.execute("SELECT id, scope FROM snapshots ORDER BY id DESC LIMIT 1").fetchone()
        else:
            latest = db.execute("SELECT id, scope FROM snapshots WHERE id = ?", (snapshot_id,)).fetchone()
        if latest is None:
            return None
        previous = db.execute(
            "SELECT id FROM snapshots WHERE scope = ? AND id < ? ORDER BY id DESC LIMIT 1",
            (latest[1], latest[0]),
        ).fetchone()
        if previous is None:
            return {"snapshot_id": latest[0], "previous_snapshot_id": None, "items": []}

        def rows(key):
            return {i: json.loads(row) for i, row in db.execute(
                "SELECT listing_id, row_json FROM observations WHERE snapshot_id = ?", (key,)
            )}

        before, after = rows(previous[0]), rows(latest[0])
        changes = []
        for i in sorted(before.keys() | after.keys()):
            old, new = before.get(i), after.get(i)
            if old is None or new is None or (old["price"], old["currency"]) != (new["price"], new["currency"]):
                changes.append(dict(new or old, change="new" if old is None else
                                    "removed" if new is None else "repriced",
                                    before_price=old["price"] if old else None,
                                    before_currency=old["currency"] if old else None))
        return {"snapshot_id": latest[0], "previous_snapshot_id": previous[0], "items": changes}


def history(path, listing_id):
    if not path.is_file():
        return []
    with closing(open_read(path)) as db:
        return [dict(json.loads(row), snapshot_id=snapshot_id, observed_utc=observed) for row, snapshot_id, observed in
                db.execute("""
                    SELECT o.row_json, s.id, s.observed_utc
                    FROM observations o JOIN snapshots s ON s.id = o.snapshot_id
                    WHERE o.listing_id = ? ORDER BY s.id
                """, (listing_id,))]
