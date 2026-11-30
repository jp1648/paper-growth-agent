import hashlib
import sqlite3
import tracemalloc

import pytest

from trader.paper_dispatch import fingerprint
from trader.research_continuation import _journal_table_fingerprint


def old_fingerprint(rows):
    return fingerprint(
        [
            [{"sha256": hashlib.sha256(c).hexdigest()} if isinstance(c, bytes) else c for c in row]
            for row in rows
        ]
    )


@pytest.mark.parametrize("rows", [[], [(None,)], [(1, 'a\n"雪', b"raw\0", 1.25), (2, "", b"", -2)]])
def test_exact_existing_canonical_hash(rows):
    assert _journal_table_fingerprint(iter(rows)) == old_fingerprint(rows)


def test_sqlite_order_and_mutation_are_preserved():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE evidence(id INTEGER, request TEXT, response BLOB)")
    db.executemany(
        "INSERT INTO evidence VALUES (?,?,?)", [(2, "request", b"response"), (1, "other", b"wire")]
    )
    query = "SELECT * FROM evidence ORDER BY rowid"
    expected = old_fingerprint(db.execute(query).fetchall())
    assert _journal_table_fingerprint(db.execute(query)) == expected
    db.execute("UPDATE evidence SET response=? WHERE id=2", (b"changed",))
    assert _journal_table_fingerprint(db.execute(query)) != expected
    assert _journal_table_fingerprint(db.execute(query + " DESC")) != _journal_table_fingerprint(
        db.execute(query)
    )
    db.close()


def test_large_wire_table_is_one_pass_and_bounded():
    # Text wires must still be hashed in full; binary wires retain original hash representation.
    def rows():
        for i in range(80):
            yield (i, str(i) + "x" * 131072, b"wire" * 4096)

    tracemalloc.start()
    actual = _journal_table_fingerprint(rows())
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert actual == old_fingerprint(rows())
    assert peak < 2 * 1024 * 1024
