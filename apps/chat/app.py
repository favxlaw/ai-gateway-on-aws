"""OpenAI-compatible streaming chat API with tenant-scoped conversation memory."""
from __future__ import annotations

import hashlib
import json
import logging
import os
from collections.abc import Callable, Iterator
from contextlib import asynccontextmanager
from typing import Any, Protocol, cast
from uuid import UUID

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import StreamingResponse
from openai import APIConnectionError, APIStatusError, AuthenticationError, OpenAI
from openai.types.chat import ChatCompletionMessageParam
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)


class MemoryStore(Protocol):
    def initialize(self) -> None: ...

    def get_history(
        self, tenant_id: str, conversation_id: UUID, limit: int
    ) -> list[dict[str, str]]: ...

    def begin_user_turn(
        self, tenant_id: str, conversation_id: UUID, content: str, limit: int
    ) -> list[dict[str, str]]: ...

    def append_message(
        self, tenant_id: str, conversation_id: UUID, role: str, content: str
    ) -> None: ...

    def delete_conversation(self, tenant_id: str, conversation_id: UUID) -> int: ...


class PostgreSQLMemory:
    """Persist chat messages without storing the caller's LiteLLM key."""

    def __init__(self, database_url: str, ttl_days: int = 30):
        if ttl_days < 1:
            raise ValueError("MEMORY_TTL_DAYS must be at least one")
        self.database_url = database_url
        self.ttl_days = ttl_days

    def _connect(self):
        import psycopg

        if not self.database_url:
            raise RuntimeError("DATABASE_URL is required for conversation memory")
        return psycopg.connect(self.database_url, connect_timeout=5)

    def initialize(self) -> None:
        with self._connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS chat_conversation_messages (
                    id BIGSERIAL PRIMARY KEY,
                    tenant_id CHAR(64) NOT NULL,
                    conversation_id UUID NOT NULL,
                    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
                    content TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    expires_at TIMESTAMPTZ NOT NULL
                )
                """
            )
            cursor.execute(
                """
                CREATE INDEX IF NOT EXISTS chat_conversation_lookup
                ON chat_conversation_messages (tenant_id, conversation_id, id)
                """
            )
            cursor.execute(
                """
                CREATE INDEX IF NOT EXISTS chat_conversation_expiry
                ON chat_conversation_messages (expires_at)
                """
            )
            cursor.execute(
                "DELETE FROM chat_conversation_messages WHERE expires_at <= now()"
            )

    def get_history(
        self, tenant_id: str, conversation_id: UUID, limit: int
    ) -> list[dict[str, str]]:
        with self._connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                "DELETE FROM chat_conversation_messages WHERE expires_at <= now()"
            )
            cursor.execute(
                """
                SELECT role, content
                FROM (
                    SELECT id, role, content
                    FROM chat_conversation_messages
                    WHERE tenant_id = %s
                      AND conversation_id = %s
                      AND expires_at > now()
                    ORDER BY id DESC
                    LIMIT %s
                ) recent
                ORDER BY id ASC
                """,
                (tenant_id, conversation_id, limit),
            )
            return [
                {"role": role, "content": content}
                for role, content in cursor.fetchall()
            ]

    def begin_user_turn(
        self, tenant_id: str, conversation_id: UUID, content: str, limit: int
    ) -> list[dict[str, str]]:
        with self._connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                (tenant_id, str(conversation_id)),
            )
            cursor.execute(
                "DELETE FROM chat_conversation_messages WHERE expires_at <= now()"
            )
            cursor.execute(
                """
                SELECT role, content
                FROM (
                    SELECT id, role, content
                    FROM chat_conversation_messages
                    WHERE tenant_id = %s
                      AND conversation_id = %s
                      AND expires_at > now()
                    ORDER BY id DESC
                    LIMIT %s
                ) recent
                ORDER BY id ASC
                """,
                (tenant_id, conversation_id, limit),
            )
            messages = [
                {"role": role, "content": message}
                for role, message in cursor.fetchall()
            ]
            cursor.execute(
                """
                INSERT INTO chat_conversation_messages
                    (tenant_id, conversation_id, role, content, expires_at)
                VALUES (%s, %s, 'user', %s, now() + (%s * interval '1 day'))
                """,
                (tenant_id, conversation_id, content, self.ttl_days),
            )
            return [*messages, {"role": "user", "content": content}]

    def append_message(
        self, tenant_id: str, conversation_id: UUID, role: str, content: str
    ) -> None:
        with self._connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                "DELETE FROM chat_conversation_messages WHERE expires_at <= now()"
            )
            cursor.execute(
                """
                INSERT INTO chat_conversation_messages
                    (tenant_id, conversation_id, role, content, expires_at)
                VALUES (%s, %s, %s, %s, now() + (%s * interval '1 day'))
                """,
                (tenant_id, conversation_id, role, content, self.ttl_days),
            )

    def delete_conversation(self, tenant_id: str, conversation_id: UUID) -> int:
        with self._connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                """
                DELETE FROM chat_conversation_messages
                WHERE tenant_id = %s AND conversation_id = %s
                """,
                (tenant_id, conversation_id),
            )
            return cursor.rowcount


class MessageRequest(BaseModel):
    content: str = Field(min_length=1, max_length=8000)
    model: str | None = Field(default=None, min_length=1, max_length=128)


def tenant_id_for(api_key: str) -> str:
    """Use a one-way key digest as the conversation tenant namespace."""
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()


def parse_bearer_token(authorization: str | None) -> str:
    if not authorization:
        raise HTTPException(status_code=401, detail="Bearer API key required")
    scheme, separator, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not separator or not token.strip():
        raise HTTPException(status_code=401, detail="Bearer API key required")
    return token.strip()


def _chunk_content(chunk: Any) -> str:
    pieces = []
    for choice in getattr(chunk, "choices", ()):
        delta = getattr(choice, "delta", None)
        content = getattr(delta, "content", None)
        if isinstance(content, str):
            pieces.append(content)
    return "".join(pieces)


def _chunk_json(chunk: Any) -> str:
    if hasattr(chunk, "model_dump_json"):
        return chunk.model_dump_json(exclude_none=True)
    if hasattr(chunk, "model_dump"):
        return json.dumps(chunk.model_dump(mode="json", exclude_none=True))
    return json.dumps(chunk, separators=(",", ":"))


def create_app(
    memory_store: MemoryStore | None = None,
    client_factory: Callable[..., Any] = OpenAI,
    base_url: str | None = None,
    default_model: str | None = None,
    max_history_messages: int | None = None,
) -> FastAPI:
    store = memory_store or PostgreSQLMemory(
        os.getenv("DATABASE_URL", ""),
        ttl_days=int(os.getenv("MEMORY_TTL_DAYS", "30")),
    )
    upstream_url = base_url or os.getenv(
        "OPENAI_BASE_URL", "http://litellm.gateway.svc.cluster.local:4000/v1"
    )
    model_default = default_model or os.getenv("DEFAULT_MODEL", "private")
    history_limit = (
        max_history_messages
        if max_history_messages is not None
        else int(os.getenv("MEMORY_MAX_MESSAGES", "20"))
    )
    if history_limit < 1:
        raise ValueError("MEMORY_MAX_MESSAGES must be at least one")

    def make_client(api_key: str):
        return client_factory(
            api_key=api_key,
            base_url=upstream_url,
            timeout=60.0,
        )

    def validate_api_key(client: Any) -> None:
        try:
            client.models.list()
        except AuthenticationError as error:
            raise HTTPException(
                status_code=401, detail="LiteLLM rejected the API key"
            ) from error
        except APIStatusError as error:
            if error.status_code in (401, 403):
                raise HTTPException(
                    status_code=401, detail="LiteLLM rejected the API key"
                ) from error
            raise HTTPException(
                status_code=502, detail="LiteLLM API key validation failed"
            ) from error
        except APIConnectionError as error:
            raise HTTPException(
                status_code=503, detail="LiteLLM is unavailable for key validation"
            ) from error
        except Exception as error:
            logger.warning("LiteLLM key validation failed: %s", type(error).__name__)
            raise HTTPException(
                status_code=502, detail="LiteLLM API key validation failed"
            ) from error

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        store.initialize()
        yield

    app = FastAPI(title="AI Gateway Chat", lifespan=lifespan)

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    @app.get("/v1/conversations/{conversation_id}")
    def get_conversation(
        conversation_id: UUID,
        authorization: str | None = Header(default=None),
    ):
        api_key = parse_bearer_token(authorization)
        validate_api_key(make_client(api_key))
        messages = store.get_history(
            tenant_id_for(api_key), conversation_id, history_limit
        )
        return {"conversation_id": str(conversation_id), "messages": messages}

    @app.delete("/v1/conversations/{conversation_id}")
    def delete_conversation(
        conversation_id: UUID,
        authorization: str | None = Header(default=None),
    ):
        api_key = parse_bearer_token(authorization)
        validate_api_key(make_client(api_key))
        deleted = store.delete_conversation(tenant_id_for(api_key), conversation_id)
        return {"deleted": deleted}

    @app.post("/v1/conversations/{conversation_id}/messages")
    def send_message(
        conversation_id: UUID,
        request: MessageRequest,
        authorization: str | None = Header(default=None),
    ):
        api_key = parse_bearer_token(authorization)
        tenant_id = tenant_id_for(api_key)
        client = make_client(api_key)
        validate_api_key(client)
        messages = store.begin_user_turn(
            tenant_id,
            conversation_id,
            request.content,
            max(0, history_limit - 1),
        )
        model = request.model or model_default

        def events() -> Iterator[str]:
            answer: list[str] = []
            try:
                stream = client.chat.completions.create(
                    model=model,
                    messages=cast(list[ChatCompletionMessageParam], messages),
                    stream=True,
                )
                for chunk in stream:
                    answer.append(_chunk_content(chunk))
                    yield f"data: {_chunk_json(chunk)}\n\n"
                if any(answer):
                    store.append_message(
                        tenant_id, conversation_id, "assistant", "".join(answer)
                    )
                yield "data: [DONE]\n\n"
            except Exception:
                logger.exception("Streaming model request failed")
                error = json.dumps(
                    {"error": {"message": "Streaming model request failed"}}
                )
                yield f"event: error\ndata: {error}\n\n"

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    return app


app = create_app()
