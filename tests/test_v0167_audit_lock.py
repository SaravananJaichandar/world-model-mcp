"""
v0.16.7: an audit append never carries on without audit.db's write lock,
and appends in one process take turns.

On 0.16.6, append_entry swallowed a failed BEGIN IMMEDIATE. A writer that
waited past SQLite's busy timeout went on without the lock, read a stale
MAX(seq) and failed with "UNIQUE constraint failed: tamper_evident_log.seq"
after its event was already committed. Seen in Etch's checks under load:
1 to 5 of 20 record_event calls sent at once failed.
"""

from __future__ import annotations

import asyncio
import sqlite3

import aiosqlite
import pytest

from world_model_server import tamper_evident
from world_model_server.knowledge_graph import KnowledgeGraph
from world_model_server.models import Event


pytestmark = pytest.mark.asyncio


class _CommitsOtherWriterBeforeInsert:
    """The append's own connection, which lets another writer commit just
    before the append inserts: the moment 0.16.6 got wrong, made to happen
    on every run instead of after a 5 s busy wait."""

    def __init__(self, db, other):
        self._db, self._other = db, other

    @property
    def in_transaction(self):
        return self._db.in_transaction

    async def execute(self, sql, *args):
        if sql.lstrip().startswith("INSERT INTO tamper_evident_log") and self._other.in_transaction:
            self._other.execute("COMMIT")
        return await self._db.execute(sql, *args)


async def test_an_append_that_cannot_take_the_lock_raises_and_does_not_reuse_a_taken_seq(tmp_path):
    db_file = tmp_path / "audit.db"
    async with aiosqlite.connect(db_file) as db:
        await tamper_evident.create_schema(db)
        await db.commit()

    other = sqlite3.connect(db_file, isolation_level=None, timeout=0)
    other.execute("BEGIN IMMEDIATE")
    other.execute(
        "INSERT INTO tamper_evident_log (seq, kind, row_id, row_hash, prev_hash, entry_hash, ts) "
        "VALUES (1, 'event_create', 'other', 'h', ?, 'e', 't')",
        (tamper_evident.GENESIS_HASH,),
    )
    try:
        async with aiosqlite.connect(db_file, timeout=0) as db:
            with pytest.raises(sqlite3.OperationalError):
                await tamper_evident.append_entry(
                    _CommitsOtherWriterBeforeInsert(db, other), "event_create", "mine", {"id": "mine"}
                )
    finally:
        if other.in_transaction:
            other.execute("COMMIT")
        other.close()

    async with aiosqlite.connect(db_file) as db:
        cur = await db.execute("SELECT seq, row_id FROM tamper_evident_log ORDER BY seq")
        assert await cur.fetchall() == [(1, "other")]


async def test_an_append_inside_an_open_transaction_uses_it(tmp_path):
    db_file = tmp_path / "audit.db"
    async with aiosqlite.connect(db_file) as db:
        await tamper_evident.create_schema(db)
        await db.commit()
        await db.execute("BEGIN IMMEDIATE")
        await tamper_evident.append_entry(db, "event_create", "e1", {"id": "e1"})
        await db.commit()
        cur = await db.execute("SELECT seq FROM tamper_evident_log")
        assert [r[0] for r in await cur.fetchall()] == [1]


async def test_writes_sent_at_once_with_an_epoch_signed_on_every_write_are_all_chained(
    tmp_path, monkeypatch,
):
    monkeypatch.setenv("WORLD_MODEL_AUDIT_LOG", "on")
    monkeypatch.setenv("WORLD_MODEL_AUDIT_LOG_EPOCH_SIZE", "1")
    kg = KnowledgeGraph(str(tmp_path))
    await kg.initialize()

    n = 30
    events = [
        Event(session_id="sess-lock", event_type="tool_call", tool_name=f"w{i:02d}",
              reasoning=f"write {i}", success=True)
        for i in range(n)
    ]
    await asyncio.gather(*(kg.create_event(e) for e in events))

    async with aiosqlite.connect(kg.audit_db) as db:
        cur = await db.execute(
            "SELECT seq, kind, row_id, prev_hash, entry_hash FROM tamper_evident_log ORDER BY seq"
        )
        rows = await cur.fetchall()
    assert [r[0] for r in rows] == list(range(1, n + 1))
    assert sorted(r[2] for r in rows if r[1] == "event_create") == sorted(e.id for e in events)
    for prev, row in zip(rows, rows[1:]):
        assert row[3] == prev[4]
