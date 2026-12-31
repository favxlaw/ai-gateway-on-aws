"""Tests for the interactive SSE chat and tenant-isolated conversation memory."""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient
from openai import AuthenticationError

from apps.chat.app import PostgreSQLMemory, create_app, tenant_id_for


class Memory:
    def __init__(self):
        self.rows = {}
        self.initialized = False

    def initialize(self):
        self.initialized = True

    def get_history(self, tenant_id, conversation_id, limit):
        if limit < 1:
            return []
        return list(self.rows.get((tenant_id, str(conversation_id)), []))[-limit:]

    def begin_user_turn(self, tenant_id, conversation_id, content, limit):
        history = self.get_history(tenant_id, conversation_id, limit)
        self.append_message(tenant_id, conversation_id, "user", content)
        return [*history, {"role": "user", "content": content}]

    def append_message(self, tenant_id, conversation_id, role, content):
        key = (tenant_id, str(conversation_id))
        self.rows.setdefault(key, []).append({"role": role, "content": content})

    def delete_conversation(self, tenant_id, conversation_id):
        return len(self.rows.pop((tenant_id, str(conversation_id)), []))


class Chunk:
    def __init__(self, content):
        self.choices = [SimpleNamespace(delta=SimpleNamespace(content=content))]
        self.content = content

    def model_dump_json(self, **kwargs):
        return json.dumps({"choices": [{"delta": {"content": self.content}}]})


class ChatTests(unittest.TestCase):
    def test_rejects_nonpositive_memory_retention(self):
        with self.assertRaises(ValueError):
            PostgreSQLMemory("postgresql://db/test", ttl_days=0)

    def setUp(self):
        self.memory = Memory()
        self.create = Mock(return_value=iter([Chunk("hello"), Chunk(" there")]))
        self.list_models = Mock(return_value=[])

        self.client_init_args: dict[str, object] | None = None
        test_case = self

        class Client:
            def __init__(inner, **kwargs):
                test_case.client_init_args = kwargs
                inner.models = SimpleNamespace(list=test_case.list_models)
                inner.chat = SimpleNamespace(
                    completions=SimpleNamespace(create=test_case.create)
                )

        self.client_factory = Client
        self.app = create_app(
            memory_store=self.memory,
            client_factory=self.client_factory,
            base_url="http://litellm.test/v1",
            default_model="private",
            max_history_messages=8,
        )
        self.http = self.enterContext(TestClient(self.app))
        self.assertTrue(self.memory.initialized)
        self.key = "sk-team-secret"
        self.conversation_id = str(uuid4())

    def test_streams_and_persists_conversation_context(self):
        tenant = tenant_id_for(self.key)
        self.memory.rows[(tenant, self.conversation_id)] = [
            {"role": "user", "content": "My name is Ada."},
            {"role": "assistant", "content": "Hello, Ada."},
        ]

        response = self.http.post(
            f"/v1/conversations/{self.conversation_id}/messages",
            headers={"Authorization": f"Bearer {self.key}"},
            json={"content": "What is my name?"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("text/event-stream", response.headers["content-type"])
        self.assertIn('data: {"choices": [{"delta": {"content": "hello"}}]}', response.text)
        self.assertIn("data: [DONE]", response.text)
        self.assertEqual(self.client_init_args, {
            "api_key": self.key,
            "base_url": "http://litellm.test/v1",
            "timeout": 60.0,
        })
        args = self.create.call_args.kwargs
        self.assertTrue(args["stream"])
        self.assertEqual(args["model"], "private")
        self.assertEqual(
            args["messages"],
            [
                {"role": "user", "content": "My name is Ada."},
                {"role": "assistant", "content": "Hello, Ada."},
                {"role": "user", "content": "What is my name?"},
            ],
        )
        self.assertEqual(
            self.memory.rows[(tenant, self.conversation_id)][-2:],
            [
                {"role": "user", "content": "What is my name?"},
                {"role": "assistant", "content": "hello there"},
            ],
        )

    def test_stream_context_is_bounded_to_configured_message_count(self):
        tenant = tenant_id_for(self.key)
        self.memory.rows[(tenant, self.conversation_id)] = [
            {"role": "user", "content": f"turn-{number}"}
            for number in range(10)
        ]

        response = self.http.post(
            f"/v1/conversations/{self.conversation_id}/messages",
            headers={"Authorization": f"Bearer {self.key}"},
            json={"content": "latest"},
        )

        self.assertEqual(response.status_code, 200)
        messages = self.create.call_args.kwargs["messages"]
        self.assertEqual(len(messages), 8)
        self.assertEqual(messages[0]["content"], "turn-3")
        self.assertEqual(messages[-1]["content"], "latest")

    def test_memory_is_isolated_by_bearer_key(self):
        tenant = tenant_id_for(self.key)
        self.memory.rows[(tenant, self.conversation_id)] = [
            {"role": "user", "content": "private note"}
        ]

        response = self.http.get(
            f"/v1/conversations/{self.conversation_id}",
            headers={"Authorization": "Bearer sk-another-team"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["messages"], [])

    def test_rejects_zero_history_limit(self):
        with self.assertRaises(ValueError):
            create_app(memory_store=self.memory, max_history_messages=0)

    def test_litellm_validation_failure_stores_no_prompt(self):
        self.list_models.side_effect = RuntimeError("service unavailable")

        response = self.http.post(
            f"/v1/conversations/{self.conversation_id}/messages",
            headers={"Authorization": f"Bearer {self.key}"},
            json={"content": "private prompt"},
        )

        self.assertEqual(response.status_code, 502)
        self.assertEqual(self.memory.rows, {})
        self.create.assert_not_called()

    def test_rejects_revoked_litellm_key_before_reading_memory(self):
        request = httpx.Request("GET", "http://litellm.test/v1/models")
        response = httpx.Response(401, request=request)
        self.list_models.side_effect = AuthenticationError(
            "unauthorized", response=response, body={"error": "invalid key"}
        )
        tenant = tenant_id_for(self.key)
        self.memory.rows[(tenant, self.conversation_id)] = [
            {"role": "user", "content": "private note"}
        ]

        result = self.http.get(
            f"/v1/conversations/{self.conversation_id}",
            headers={"Authorization": f"Bearer {self.key}"},
        )

        self.assertEqual(result.status_code, 401)
        self.assertEqual(self.memory.rows[(tenant, self.conversation_id)], [
            {"role": "user", "content": "private note"}
        ])

    def test_requires_bearer_key(self):
        response = self.http.post(
            f"/v1/conversations/{self.conversation_id}/messages",
            json={"content": "hello"},
        )

        self.assertEqual(response.status_code, 401)
        self.create.assert_not_called()

    def test_upstream_error_is_an_sse_event_and_does_not_save_partial_answer(self):
        self.create.side_effect = RuntimeError("upstream unavailable")

        with patch("apps.chat.app.logger.exception"):
            response = self.http.post(
                f"/v1/conversations/{self.conversation_id}/messages",
                headers={"Authorization": f"Bearer {self.key}"},
                json={"content": "hello"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertIn("event: error", response.text)
        self.assertNotIn("data: [DONE]", response.text)
        self.assertEqual(
            self.memory.rows[(tenant_id_for(self.key), self.conversation_id)],
            [{"role": "user", "content": "hello"}],
        )

    def test_can_delete_only_the_callers_conversation(self):
        tenant = tenant_id_for(self.key)
        self.memory.rows[(tenant, self.conversation_id)] = [
            {"role": "user", "content": "private note"}
        ]

        other = self.http.delete(
            f"/v1/conversations/{self.conversation_id}",
            headers={"Authorization": "Bearer sk-another-team"},
        )
        self.assertEqual(other.json(), {"deleted": 0})
        self.assertIn((tenant, self.conversation_id), self.memory.rows)

        response = self.http.delete(
            f"/v1/conversations/{self.conversation_id}",
            headers={"Authorization": f"Bearer {self.key}"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"deleted": 1})
        self.assertNotIn((tenant, self.conversation_id), self.memory.rows)


if __name__ == "__main__":
    unittest.main()
