"""Activity-local identity proof for already validated immutable research parents.

Every use re-reads authoritative content. This is not a stat/mtime cache and does
not replace current child authority, portfolio, funding, pause or expiry checks.
"""

import copy
import fcntl
import json
import os
import re
import sqlite3
import stat
import threading
from pathlib import Path

from .paper_dispatch import fingerprint
from .research_continuation import _hash_bytes, _journal_table_fingerprint, _read, _require
from .research_manifest import run_directory


class _ReadSet:
    def __init__(self, db):
        self.db = db
        self.queries = {}

    def execute(self, sql, parameters=()):
        _require(sql.lstrip().upper().startswith("SELECT "), "Parent proof permits SELECT only")
        parameters = tuple(parameters)
        rows = self.db.execute(sql, parameters).fetchall()
        key = (sql, parameters)
        digest = _journal_table_fingerprint(rows)
        previous = self.queries.setdefault(key, digest)
        _require(previous == digest, "Parent ledger changed during validation")
        return _Rows(rows)


class _Rows:
    def __init__(self, rows):
        self.rows = rows
        self.offset = 0

    def __iter__(self):
        while self.offset < len(self.rows):
            yield self.fetchone()

    def fetchone(self):
        if self.offset == len(self.rows):
            return None
        row = self.rows[self.offset]
        self.offset += 1
        return row

    def fetchall(self):
        rows = self.rows[self.offset :]
        self.offset = len(self.rows)
        return rows


class _TrackingStore:
    def __init__(self, store):
        self.scope = store.scope
        self.experiment = store.experiment
        self.db = _ReadSet(store.db)

    def get(self, key, kind="state", scope=None):
        row = self.db.execute(
            "SELECT body FROM documents WHERE scope=? AND kind=? AND key=?",
            (scope or self.scope, kind, key),
        ).fetchone()
        return json.loads(row[0]) if row else None


def _inventory(root, bundle):
    files, journals, seen = {}, {}, set()
    while bundle is not None:
        run = bundle["parent"]["run_key"]
        _require(run not in seen and len(seen) < 8, "Invalid parent proof ancestry")
        seen.add(run)
        directory = run_directory(root, run)
        _require(not directory.is_symlink(), "Symlink parent directory")
        manifest = directory / "manifest.json"
        raw = _read(manifest)
        _require(fingerprint(json.loads(raw)) == fingerprint(bundle["manifest"]), "Parent manifest differs")
        files[manifest] = _hash_bytes(raw)
        path = directory / "operations.sqlite"
        _require(not path.is_symlink(), "Symlink parent journal")
        with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as db:
            schema = _journal_table_fingerprint(
                db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name")
            )
        journals[path] = (copy.deepcopy(bundle["journal_tables_sha256"]), schema)
        ancestor = bundle.get("ancestor_bundle")
        if ancestor is not None:
            path = directory / "continuation.json"
            raw = _read(path)
            _require(fingerprint(json.loads(raw)) == fingerprint(ancestor), "Parent continuation differs")
            files[path] = _hash_bytes(raw)
        bundle = ancestor
    return files, journals


def _check_files(files):
    for path, expected in files.items():
        _require(not path.parent.is_symlink(), "Symlink parent directory")
        _require(_hash_bytes(_read(path)) == expected, "Parent file content changed")


def _check_journals(journals):
    for path, (expected, schema) in journals.items():
        _require(not path.parent.is_symlink() and not path.is_symlink(), "Symlink parent journal")
        fd = os.open(str(path) + ".lock", os.O_RDWR | os.O_NOFOLLOW)
        try:
            _require(stat.S_ISREG(os.fstat(fd).st_mode), "Regular parent lock required")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as db:
                db.execute("BEGIN")
                _require(
                    _journal_table_fingerprint(
                        db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name")
                    )
                    == schema,
                    "Parent journal schema changed",
                )
                actual = {}
                for (table,) in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall():
                    _require(re.fullmatch("[a-z_]+", table), "Unexpected parent table name")
                    actual[table] = _journal_table_fingerprint(
                        db.execute(f'SELECT * FROM "{table}" ORDER BY rowid')
                    )
                _require(actual == expected, "Parent journal contents changed")
        finally:
            os.close(fd)


class ParentStateVerifier:
    """One activity's proven read-set; no cross-run or process-global sharing."""

    def __init__(self):
        self._lock = threading.RLock()
        self._proof = None

    def __call__(self, store, root, bundle, *, binding):
        from .research_continuation import validate_parent_state

        key = (str(Path(root).resolve()), store.scope, fingerprint(binding))
        with self._lock:
            _require(not store.db.in_transaction, "Parent proof requires a fresh ledger transaction")
            store.db.execute("BEGIN")
            try:
                if self._proof is None:
                    files, journals = _inventory(root, bundle)
                    tracking = _TrackingStore(store)
                    experiment = fingerprint(store.experiment)
                    _require(
                        tracking.get("active", scope="global") == store.experiment,
                        "Active experiment differs from current store",
                    )
                    validate_parent_state(tracking, root, bundle)
                    # Recheck everything after semantic validation before retaining
                    # a proof; a file/table/query changed during capture is refused.
                    proof = (key, experiment, files, journals, dict(tracking.db.queries))
                    # A new read transaction observes commits made during the
                    # full validation rather than rechecking its old snapshot.
                    store.db.rollback()
                    store.db.execute("BEGIN")
                    self._verify(store, proof)
                    self._proof = proof
                else:
                    _require(self._proof[0] == key, "Parent proof belongs to a different activity binding")
                    self._verify(store, self._proof)
            except Exception:
                self._proof = None
                raise
            finally:
                store.db.rollback()

    @staticmethod
    def _verify(store, proof):
        _, experiment, files, journals, queries = proof
        _require(fingerprint(store.experiment) == experiment, "Parent experiment changed")
        _check_files(files)
        _check_journals(journals)
        for (sql, parameters), expected in queries.items():
            _require(
                _journal_table_fingerprint(store.db.execute(sql, parameters)) == expected,
                "Parent authoritative ledger changed",
            )
