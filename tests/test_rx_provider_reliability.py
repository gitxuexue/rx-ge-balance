"""Credential pools and wire termination, exercised without real provider calls."""
import asyncio
import importlib.util
import json
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx
from fastapi import HTTPException

from app.core.provider_stream import validated_sse, map_openai_finish, can_optimize_gemini
from app.handler.error_handler import ProviderFailure, stream_response

ROOT = Path(__file__).resolve().parents[1]


def isolated_module(name, path, settings):
    config = types.ModuleType("app.config.config")
    config.settings = settings
    log = types.ModuleType("app.log.logger")
    log.get_api_client_logger = log.get_key_manager_logger = lambda: Mock()
    constants = types.ModuleType("app.core.constants")
    constants.DEFAULT_TIMEOUT = 2
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {"app.config.config": config, "app.log.logger": log, "app.core.constants": constants}):
        spec.loader.exec_module(module)
    return module


class Pools(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.settings = types.SimpleNamespace(MAX_FAILURES=3, API_KEYS=[], VERTEX_API_KEYS=[], PAID_KEY="paid-synthetic")
        self.module = isolated_module("rx_pools", "app/service/key/key_manager.py", self.settings)

    async def test_no_usable_key_fails_and_paid_is_independent(self):
        manager = self.module.KeyManager(["", " ", "rx-key-v1:fake", None], [])
        for method in (manager.get_next_key, manager.get_first_valid_key, manager.get_random_valid_key,
                       manager.get_next_vertex_key, manager.get_random_valid_vertex_key):
            with self.assertRaises(HTTPException) as exc:
                await method()
            self.assertEqual(exc.exception.status_code, 503)
        self.assertEqual(await manager.get_paid_key(), "paid-synthetic")
        await manager.note_provider_failure("paid-synthetic", 401, pool="paid")
        with self.assertRaises(HTTPException):
            await manager.get_paid_key()

    async def test_quarantine_round_robin_and_config_refresh(self):
        self.settings.API_KEYS = ["g-a", "g-a", "g-b"]
        self.settings.VERTEX_API_KEYS = ["g-a"]
        manager = await self.module.get_key_manager_instance()
        self.assertEqual([await manager.get_next_key() for _ in range(3)], ["g-a", "g-b", "g-a"])
        for status in (403, 429, 502):
            await manager.note_provider_failure("g-a", status)
        self.assertTrue(await manager.is_key_valid("g-a"))
        await manager.note_provider_failure("g-a", 401)
        self.assertEqual(await manager.get_next_key(), "g-b")
        self.assertEqual(await manager.get_next_vertex_key(), "g-a")
        self.settings.MAX_FAILURES = 8
        self.settings.API_KEYS = ["g-a"]
        self.assertIs(await self.module.get_key_manager_instance(), manager)
        for method, args in ((manager.get_next_key, ()), (manager.ensure_gemini_key, ("g-a",)),
                             (manager.ensure_gemini_key, ("g-b",))):
            with self.assertRaises(HTTPException) as exc:
                await method(*args)
            self.assertEqual(exc.exception.status_code, 503)
        await manager.reset_key_failure_count("g-a")
        self.assertEqual(await manager.get_next_key(), "g-a")


def sse(*records):
    return "".join("data: " + (r if isinstance(r, str) else json.dumps(r)) + "\n\n" for r in records)


async def read_sse(body, protocol="gemini", expected=1, media="text/event-stream"):
    response = httpx.Response(200, text=body, headers={"Content-Type": media})
    return [event async for event in validated_sse(response, protocol, expected_candidates=expected)]


class StreamProtocol(unittest.IsolatedAsyncioTestCase):
    async def test_gemini_frames_multiple_candidates_and_usage(self):
        body = ': comment\n\ndata: {"candidates":\ndata: [{"index":0,"content":{"parts":[{"text":"a"}]}}]}\n\n'
        body += sse({"candidates": [{"index": 0, "finishReason": "STOP"}, {"index": 1, "finishReason": "MAX_TOKENS"}]},
                    {"usageMetadata": {"totalTokenCount": 2}})
        frames = await read_sse(body, expected=2)
        self.assertEqual(len(frames), 3)
        self.assertIn("usageMetadata", frames[-1])
        self.assertEqual(len(await read_sse(sse({"promptFeedback": {"blockReason": "SAFETY"}}))), 1)

    async def test_incomplete_malformed_or_error_not_success(self):
        text = {"candidates": [{"index": 0, "content": {"parts": [{"text": "a"}]}}]}
        finish = {"candidates": [{"index": 0, "finishReason": "STOP"}]}
        cases = [
            (sse(text), 1, 502), (sse(finish).rstrip("\n"), 1, 502),
            (sse(finish), 2, 502), (sse("invalid"), 1, 502),
            (sse({"error": {"code": 429, "message": "synthetic-secret"}}), 1, 429),
            (sse(finish, text), 1, 502), ("", 1, 502),
        ]
        for body, expected, status in cases:
            with self.subTest(status=status, expected=expected):
                with self.assertRaises(ProviderFailure) as exc:
                    await read_sse(body, expected=expected)
                self.assertEqual(exc.exception.status_code, status)
                self.assertNotIn("synthetic-secret", str(exc.exception))
        with self.assertRaises(ProviderFailure):
            await read_sse(sse(finish), media="application/json")

    async def test_openai_requires_done(self):
        choice = {"choices": [{"index": 0, "delta": {"content": "x"}}]}
        self.assertEqual((await read_sse(sse(choice, "[DONE]"), "openai"))[-1], "data: [DONE]")
        for body in (sse(choice), sse("[DONE]"), sse(choice, {"error": {"code": 503}})):
            with self.assertRaises(ProviderFailure):
                await read_sse(body, "openai")

    async def test_finish_mapping_and_optimizer(self):
        tools = set()
        first = {"choices": [{"index": 1, "delta": {"tool_calls": [{}]}}]}
        map_openai_finish({"candidates": [{"index": 1}]}, first, tools)
        self.assertIsNone(first["choices"][0]["finish_reason"])
        final = {"choices": [{"index": 1, "delta": {}}, {"index": 0, "delta": {}}]}
        map_openai_finish({"candidates": [{"index": 1, "finishReason": "STOP"},
                                            {"index": 0, "finishReason": "MAX_TOKENS"}]}, final, tools)
        self.assertEqual([c["finish_reason"] for c in final["choices"]], ["tool_calls", "length"])
        filtered = map_openai_finish({"promptFeedback": {"blockReason": "SAFETY"}}, {"choices": []}, tools)
        self.assertEqual(filtered["choices"][0]["finish_reason"], "content_filter")
        plain = {"candidates": [{"content": {"parts": [{"text": "a"}]}}]}
        self.assertTrue(can_optimize_gemini(plain))
        self.assertFalse(can_optimize_gemini({**plain, "usageMetadata": {}}))
        self.assertFalse(can_optimize_gemini({"candidates": plain["candidates"] * 2}))

    async def test_disconnect_closes_prefetched_and_pending_stream(self):
        closed = []
        gate = asyncio.Event()
        async def provider(wait):
            try:
                if wait:
                    await gate.wait()
                yield "data: {}\n\n"
                await gate.wait()
            finally:
                closed.append(wait)
        pending = asyncio.create_task(stream_response(provider(True)))
        await asyncio.sleep(0)
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        response = await stream_response(provider(False))
        self.assertEqual(await anext(response.body_iterator), "data: {}\n\n")
        await response.body_iterator.aclose()
        self.assertEqual(closed, [True, False])


class RealTransport(unittest.IsolatedAsyncioTestCase):
    async def test_credentials_headers_and_401_vs_429(self):
        settings = types.SimpleNamespace(CUSTOM_HEADERS={"authorization": "override", "x-goog-api-key": "override",
                                                          "X-Demo": "value"}, PROXIES=[],
                                         PROXIES_USE_CONSISTENCY_HASH_BY_API_KEY=False)
        mod = isolated_module("rx_wire", "app/service/client/api_client.py", settings)
        manager = Mock(note_provider_failure=AsyncMock())
        requests = []
        def responder(request):
            requests.append(request)
            return httpx.Response(401 if len(requests) == 1 else 429, headers={"Retry-After": "12"})
        original = httpx.AsyncClient
        transport = httpx.MockTransport(responder)
        with patch.object(mod.httpx, "AsyncClient", side_effect=lambda **kw: original(transport=transport, **kw)):
            gemini = mod.GeminiApiClient("https://provider.invalid", key_manager=manager, pool="vertex")
            openai = mod.OpenaiApiClient("https://provider.invalid", key_manager=manager)
            with self.assertRaises(HTTPException):
                await gemini.generate_content({}, "demo", "")
            with self.assertRaises(ProviderFailure) as exc:
                await gemini.generate_content({}, "demo", "gemini-key")
            self.assertEqual(exc.exception.status_code, 401)
            with self.assertRaises(ProviderFailure) as exc:
                await openai.generate_content({}, "openai-key")
            self.assertEqual(exc.exception.headers, {"Retry-After": "12"})
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0].url.params["key"], "gemini-key")
        self.assertNotIn("authorization", requests[0].headers)
        self.assertNotIn("x-goog-api-key", requests[0].headers)
        self.assertEqual(requests[1].headers["authorization"], "Bearer openai-key")
        manager.note_provider_failure.assert_awaited_once_with("gemini-key", 401, pool="vertex")
