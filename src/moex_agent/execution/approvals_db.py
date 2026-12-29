from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any
from uuid import UUID

from psycopg import Connection
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.engine import Engine

CONSUME_APPROVAL_SA_SQL = """
UPDATE autonomy_approvals
SET used_at = clock_timestamp()
WHERE nonce = :nonce
  AND user_id = :user_id
  AND chat_id = :chat_id
  AND order_hash = :order_hash
  AND used_at IS NULL
  AND expires_at > clock_timestamp()
  AND created_at <= clock_timestamp()
  AND (expires_at - created_at) <= interval '180 seconds'
RETURNING nonce
"""

CONSUME_APPROVAL_SERVER_TIME_SQL = """
UPDATE autonomy_approvals
SET used_at = clock_timestamp()
WHERE nonce = %(nonce)s
  AND user_id = %(user_id)s
  AND chat_id = %(chat_id)s
  AND order_hash = %(order_hash)s
  AND used_at IS NULL
  AND expires_at > clock_timestamp()
  AND created_at <= clock_timestamp()
  AND (expires_at - created_at) <= interval '180 seconds'
RETURNING nonce
"""


def consume_approval_once_server_time(
    conn: Connection[Any],
    *,
    nonce: UUID,
    expected_user_id: int,
    expected_chat_id: int,
    expected_order_hash: str,
) -> bool:
    with conn.cursor() as cur:
        cur.execute(
            CONSUME_APPROVAL_SERVER_TIME_SQL,
            {
                "nonce": nonce,
                "user_id": expected_user_id,
                "chat_id": expected_chat_id,
                "order_hash": expected_order_hash,
            },
        )
        row = cur.fetchone()
    return row is not None


class PostgresL2ApprovalConsumer:
    def __init__(self, database_dsn: SecretStr) -> None:
        self._dsn = database_dsn

    def __repr__(self) -> str:
        return f"{type(self).__name__}(database_dsn=SecretStr('**********'))"

    async def __call__(
        self,
        nonce: UUID,
        user_id: int,
        chat_id: int,
        order_hash: str,
        now: datetime,
    ) -> bool:
        del now
        return await asyncio.to_thread(self._consume, nonce, user_id, chat_id, order_hash)

    def _consume(self, nonce: UUID, user_id: int, chat_id: int, order_hash: str) -> bool:
        import psycopg

        with psycopg.connect(self._dsn.get_secret_value()) as conn:
            consumed = consume_approval_once_server_time(
                conn,
                nonce=nonce,
                expected_user_id=user_id,
                expected_chat_id=chat_id,
                expected_order_hash=order_hash,
            )
            conn.commit()
            return consumed


class EngineL2ApprovalConsumer:
    """Atomic server-time nonce consume over SQLAlchemy Engine (commits in engine.begin())."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def __repr__(self) -> str:
        return f"{type(self).__name__}(engine=masked)"

    async def __call__(
        self,
        nonce: UUID,
        user_id: int,
        chat_id: int,
        order_hash: str,
        now: datetime,
    ) -> bool:
        del now
        return await asyncio.to_thread(self._consume, nonce, user_id, chat_id, order_hash)

    def _consume(self, nonce: UUID, user_id: int, chat_id: int, order_hash: str) -> bool:
        with self._engine.begin() as conn:
            conn.execute(
                text("SET LOCAL synchronous_commit = on"),
            )
            row = conn.execute(
                text(CONSUME_APPROVAL_SA_SQL),
                {
                    "nonce": nonce,
                    "user_id": user_id,
                    "chat_id": chat_id,
                    "order_hash": order_hash,
                },
            ).first()
        return row is not None
