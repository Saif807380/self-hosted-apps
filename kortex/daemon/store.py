"""Postgres storage: pydantic-ai's ConversationStore, and the spend log.

ConversationStore does the work of deciding which messages are new, where a
history branches and what a paused run is waiting on. A backend supplies the
storage primitives below. Records and entries are stored whole as JSON
(pydantic round-trips them exactly), beside the few columns queries need.
"""

import dataclasses
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal

from psycopg import errors
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool
from pydantic import TypeAdapter
from pydantic_ai.conversation_store import (
    ConversationConflict,
    ConversationDetails,
    ConversationEntry,
    ConversationRecord,
    ConversationStore,
)
from pydantic_ai.usage import RunUsage

RECORD = TypeAdapter(ConversationRecord)
ENTRY = TypeAdapter(ConversationEntry)

# Entries reachable from any remaining conversation's head or saved branches.
REACHABLE_ENTRIES = """
WITH RECURSIVE roots AS (
    SELECT head_id AS id FROM conversations WHERE head_id IS NOT NULL
    UNION
    SELECT jsonb_array_elements_text(record -> 'branches') FROM conversations
), reachable AS (
    SELECT id FROM roots
    UNION
    SELECT e.parent_id FROM conversation_entries e JOIN reachable r ON e.id = r.id
    WHERE e.parent_id IS NOT NULL
)
SELECT id FROM reachable
"""


class PostgresConversationStore(ConversationStore):
    def __init__(self, pool: AsyncConnectionPool) -> None:
        self._pool = pool

    async def read_record(self, conversation_id: str) -> ConversationRecord | None:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT record FROM conversations WHERE conversation_id = %s", (conversation_id,)
            )
            row = await cursor.fetchone()
        return None if row is None else RECORD.validate_python(row[0])

    async def read_records(self, *, scope: str | None = None, limit: int | None = None) -> Sequence[ConversationRecord]:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT record FROM conversations"
                " WHERE %(scope)s::text IS NULL OR scope = %(scope)s"
                " ORDER BY updated_at DESC LIMIT %(limit)s",
                {"scope": scope, "limit": limit},
            )
            rows = await cursor.fetchall()
        return [RECORD.validate_python(record) for (record,) in rows]

    async def write_record(
        self,
        record: ConversationRecord,
        *,
        new_entries: Sequence[ConversationEntry] = (),
        expected_revision: str | None,
    ) -> None:
        try:
            async with self._pool.connection() as conn, conn.transaction():
                stored = await _locked_record(conn, record.conversation_id)
                if (stored.revision if stored else None) != expected_revision:
                    raise ConversationConflict(record.conversation_id)
                for entry in new_entries:
                    await conn.execute(
                        "INSERT INTO conversation_entries (id, parent_id, entry) VALUES (%s, %s, %s)",
                        (entry.id, entry.parent_id, _json(ENTRY, entry)),
                    )
                if stored is not None:
                    # A save never changes title or metadata; `update` owns those.
                    record = dataclasses.replace(record, title=stored.title, metadata=stored.metadata)
                await conn.execute(
                    "INSERT INTO conversations (conversation_id, scope, revision, head_id, updated_at, record)"
                    " VALUES (%s, %s, %s, %s, %s, %s)"
                    " ON CONFLICT (conversation_id) DO UPDATE SET scope = EXCLUDED.scope,"
                    " revision = EXCLUDED.revision, head_id = EXCLUDED.head_id,"
                    " updated_at = EXCLUDED.updated_at, record = EXCLUDED.record",
                    (record.conversation_id, record.scope, record.revision, record.head_id,
                     record.updated_at, _json(RECORD, record)),
                )
        except (errors.UniqueViolation, errors.ForeignKeyViolation) as exc:
            # Created concurrently, or its head or an entry's parent was released by a delete.
            raise ConversationConflict(record.conversation_id) from exc

    async def write_details(
        self,
        conversation_id: str,
        details: ConversationDetails,
        *,
        expected_revision: str,
        expected: ConversationDetails | None = None,
    ) -> ConversationRecord:
        async with self._pool.connection() as conn, conn.transaction():
            stored = await _locked_record(conn, conversation_id)
            if stored is None or stored.revision != expected_revision:
                raise ConversationConflict(conversation_id)
            if expected and any(getattr(stored, key) != value for key, value in expected.items()):
                raise ConversationConflict(conversation_id)
            updated = dataclasses.replace(stored, **details)
            await conn.execute(
                "UPDATE conversations SET record = %s WHERE conversation_id = %s",
                (_json(RECORD, updated), conversation_id),
            )
        return updated

    async def delete_record(self, conversation_id: str, *, expected_revision: str) -> None:
        async with self._pool.connection() as conn, conn.transaction():
            stored = await _locked_record(conn, conversation_id)
            if stored is None or stored.revision != expected_revision:
                raise ConversationConflict(conversation_id)
            await conn.execute("DELETE FROM conversations WHERE conversation_id = %s", (conversation_id,))
            await conn.execute(f"DELETE FROM conversation_entries WHERE id NOT IN ({REACHABLE_ENTRIES})")

    async def read_entry(self, entry_id: str) -> ConversationEntry:
        async with self._pool.connection() as conn:
            cursor = await conn.execute("SELECT entry FROM conversation_entries WHERE id = %s", (entry_id,))
            row = await cursor.fetchone()
        if row is None:
            raise KeyError(entry_id)
        return ENTRY.validate_python(row[0])

    async def read_history(self, head_id: str | None, *, limit: int | None = None) -> list[ConversationEntry]:
        """One recursive query instead of the base class's one query per entry."""
        if head_id is None:
            return []
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                "WITH RECURSIVE chain AS ("
                "  SELECT id, parent_id, entry, 1 AS depth FROM conversation_entries WHERE id = %(head)s"
                "  UNION ALL"
                "  SELECT e.id, e.parent_id, e.entry, c.depth + 1"
                "  FROM conversation_entries e JOIN chain c ON e.id = c.parent_id"
                "  WHERE %(limit)s::int IS NULL OR c.depth < %(limit)s"
                ") SELECT entry FROM chain ORDER BY depth DESC",
                {"head": head_id, "limit": limit},
            )
            rows = await cursor.fetchall()
        return [ENTRY.validate_python(entry) for (entry,) in rows]


async def _locked_record(conn, conversation_id: str) -> ConversationRecord | None:
    cursor = await conn.execute(
        "SELECT record FROM conversations WHERE conversation_id = %s FOR UPDATE", (conversation_id,)
    )
    row = await cursor.fetchone()
    return None if row is None else RECORD.validate_python(row[0])


def _json(adapter: TypeAdapter, value) -> Jsonb:
    return Jsonb(adapter.dump_python(value, mode="json"))


# ---------------------------------------------------------------- spend log

async def record_spend(
    pool: AsyncConnectionPool,
    *,
    conversation_id: str,
    mode: str,
    model: str,
    usage: RunUsage,
    cost_usd: Decimal,
) -> None:
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO spend (conversation_id, mode, model, requests, input_tokens, output_tokens,"
            " cache_read_tokens, cache_write_tokens, cost_usd) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (conversation_id, mode, model, usage.requests, usage.input_tokens, usage.output_tokens,
             usage.cache_read_tokens, usage.cache_write_tokens, cost_usd),
        )


async def spent_on_chat(pool: AsyncConnectionPool, conversation_id: str) -> Decimal:
    async with pool.connection() as conn:
        cursor = await conn.execute(
            "SELECT coalesce(sum(cost_usd), 0) FROM spend WHERE conversation_id = %s", (conversation_id,)
        )
        (total,) = await cursor.fetchone()
    return total


async def spent_since(pool: AsyncConnectionPool, since: datetime, *, mode: str | None = None) -> Decimal:
    async with pool.connection() as conn:
        cursor = await conn.execute(
            "SELECT coalesce(sum(cost_usd), 0) FROM spend"
            " WHERE created_at >= %(since)s AND (%(mode)s::text IS NULL OR mode = %(mode)s)",
            {"since": since, "mode": mode},
        )
        (total,) = await cursor.fetchone()
    return total


async def allow_command(pool: AsyncConnectionPool, argv: Sequence[str], *, from_chat: str) -> None:
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO allowed_commands (argv, from_chat) VALUES (%s, %s) ON CONFLICT (argv) DO NOTHING",
            (list(argv), from_chat),
        )


async def use_allowed_command(pool: AsyncConnectionPool, argv: Sequence[str]) -> bool:
    """Whether the user always-allowed exactly this command; if so, marks it used."""
    async with pool.connection() as conn:
        cursor = await conn.execute(
            "UPDATE allowed_commands SET last_used = now() WHERE argv = %s RETURNING id", (list(argv),)
        )
        return await cursor.fetchone() is not None


async def allowed_commands(pool: AsyncConnectionPool) -> list[dict]:
    async with pool.connection() as conn:
        cursor = await conn.execute(
            "SELECT id, argv, created_at, last_used FROM allowed_commands ORDER BY id"
        )
        return [
            {"id": id_, "argv": argv, "created_at": created, "last_used": used}
            for id_, argv, created, used in await cursor.fetchall()
        ]


async def forget_allowed_command(pool: AsyncConnectionPool, rule_id: int) -> bool:
    async with pool.connection() as conn:
        cursor = await conn.execute("DELETE FROM allowed_commands WHERE id = %s RETURNING id", (rule_id,))
        return await cursor.fetchone() is not None
