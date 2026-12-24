"""No network, no credentials: provider failure, single attempt and stream contracts."""
import ast
import asyncio
from contextlib import aclosing
import datetime
import json
import time
import importlib.util
import logging
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.handler.error_handler import safe_failure, ProviderFailure, handle_route_errors, retry_after, stream_response, record_stream_terminal
from app.handler.retry_handler import RetryHandler
from app.core.file_access import resolve_file_key, reject_file_references


class ProviderDelivery(unittest.IsolatedAsyncioTestCase):
    async def test_generation_429_is_not_replayed(self):
        manager = Mock(handle_api_failure=AsyncMock())
        request = AsyncMock(side_effect=ProviderFailure(429, "60"))
        route = RetryHandler()(request)
        with self.assertRaises(ProviderFailure) as ctx:
            await route(api_key="synthetic", key_manager=manager)
        self.assertEqual(ctx.exception.headers, {"Retry-After": "60"})
        request.assert_awaited_once()
        manager.handle_api_failure.assert_not_awaited()

    async def test_real_client_mock_transport(self):
        config = types.ModuleType("app.config.config")
        config.settings = types.SimpleNamespace(CUSTOM_HEADERS={"X-Example": "synthetic"}, PROXIES=[])
        log = types.ModuleType("app.log.logger")
        log.get_api_client_logger = lambda: Mock()
        constants = types.ModuleType("app.core.constants")
        constants.DEFAULT_TIMEOUT = 2
        src = Path(__file__).resolve().parents[1] / "app/service/client/api_client.py"
        spec = importlib.util.spec_from_file_location("rx_client_test", src)
        mod = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"app.config.config": config, "app.log.logger": log, "app.core.constants": constants}):
            spec.loader.exec_module(mod)
        calls = []
        def responder(req):
            calls.append(req)
            return httpx.Response(429, headers={"Retry-After": "31"}, text="synthetic-secret-provider-body")
        transport = httpx.MockTransport(responder)
        original = httpx.AsyncClient
        with patch.object(mod.httpx, "AsyncClient", side_effect=lambda **kw: original(transport=transport, **kw)):
            client = mod.GeminiApiClient("https://provider.invalid")
            for operation in (
                lambda: client.generate_content({}, "example", "synthetic"),
                lambda: anext(client.stream_generate_content({}, "example", "synthetic")),
            ):
                with self.assertRaises(ProviderFailure) as ctx:
                    await operation()
                self.assertEqual(ctx.exception.status_code, 429)
                self.assertEqual(ctx.exception.headers["Retry-After"], "31")
                self.assertNotIn("synthetic-secret-provider-body", str(ctx.exception))
        self.assertEqual(len(calls), 2)


    async def test_each_real_service_stream_attempts_once(self):
        # Compile the actual method without initializing databases or provider SDKs.
        targets = (
            ("chat/gemini_chat_service.py", "stream_generate_content"),
            ("chat/vertex_express_chat_service.py", "stream_generate_content"),
            ("chat/openai_chat_service.py", "_handle_stream_completion"),
            ("openai_compatiable/openai_compatiable_service.py", "_handle_stream_completion"),
        )
        root = Path(__file__).resolve().parents[1] / "app/service"
        for filename, method in targets:
            with self.subTest(adapter=filename):
                calls = []
                async def provider(*args):
                    calls.append(args)
                    yield 'data: {"delta":"one"}'
                    raise ProviderFailure(429, "60")
                manager = Mock(handle_api_failure=AsyncMock())
                service = types.SimpleNamespace(
                    api_client=types.SimpleNamespace(stream_generate_content=provider),
                    key_manager=manager,
                    response_handler=types.SimpleNamespace(handle_response=lambda value, *_a, **_kw: value),
                    _extract_text_from_response=lambda value: "",
                    _real_stream_logic_impl=provider,
                )
                request = types.SimpleNamespace(model_dump=lambda: {})
                namespace = dict(
                    asyncio=asyncio, aclosing=aclosing, record_stream_terminal=record_stream_terminal,
                    datetime=datetime, time=time, json=json, settings=types.SimpleNamespace(
                        FAKE_STREAM_ENABLED=False, STREAM_OPTIMIZER_ENABLED=False, ERROR_LOG_RECORD_REQUEST_BODY=False,
                        BASE_URL="https://provider.invalid/v1beta",
                    ),
                    safe_failure=safe_failure, logger=Mock(), add_error_log=AsyncMock(), add_request_log=AsyncMock(),
                    _build_payload=lambda *_: {}, resolve_file_key=resolve_file_key, reject_file_references=reject_file_references,
                    get_owned_file_record_by_name=AsyncMock(),
                )
                tree = ast.parse((root / filename).read_text())
                node = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == method)
                module = ast.Module(body=[node], type_ignores=[])
                exec(compile(module, filename, "exec", flags=__import__("__future__").annotations.compiler_flag), namespace)
                stream = namespace[method](service, "demo", request if method == "stream_generate_content" else {}, "synthetic")
                first = await anext(stream)
                self.assertIn("one", first)
                with self.assertRaises(ProviderFailure) as exc:
                    await anext(stream)
                self.assertEqual(exc.exception.status_code, 429)
                self.assertEqual(exc.exception.headers, {"Retry-After": "60"})
                self.assertEqual(len(calls), 1)
                manager.handle_api_failure.assert_not_awaited()
                namespace["add_request_log"].assert_awaited_once()

    def test_retry_after_header_validation(self):
        self.assertEqual(retry_after("30"), "30")
        self.assertEqual(retry_after("Wed, 21 Oct 2015 07:28:00 GMT"), "Wed, 21 Oct 2015 07:28:00 GMT")
        for bad in ("-3", "20\r\nInjected: yes", "999x", "١٢", "9"*129, ""):
            self.assertIsNone(retry_after(bad))


class StreamBoundary(unittest.TestCase):
    def setUp(self):
        self.app = FastAPI()
        self.calls = []
        self.closed = []

        @self.app.get("/stream/{mode}")
        async def route(mode: str):
            async def provider():
                self.calls.append(mode)
                try:
                    if mode == "limited":
                        raise ProviderFailure(429, "60")
                    if mode == "empty":
                        return
                    yield 'data: {"delta":"hello"}\n\n'
                    if mode == "broken":
                        raise httpx.ReadError("synthetic-secret")
                    yield "data: [DONE]\n\n"
                finally:
                    self.closed.append(mode)
            return await stream_response(provider())

        @self.app.get("/normal")
        async def normal():
            async with handle_route_errors(logging.getLogger("test"), "test"):
                raise ProviderFailure(429, "42")

        self.client = TestClient(self.app)

    def test_rate_limit_before_first_frame(self):
        r = self.client.get("/stream/limited")
        self.assertEqual(r.status_code, 429)
        self.assertEqual(r.headers["Retry-After"], "60")
        self.assertEqual(self.calls, ["limited"])
        self.assertEqual(self.closed, ["limited"])

    def test_after_first_frame_failure_is_terminal(self):
        r = self.client.get("/stream/broken")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.text.count("hello"), 1)
        self.assertIn('"code": 502', r.text)
        self.assertNotIn("[DONE]", r.text)
        self.assertNotIn("synthetic-secret", r.text)
        self.assertEqual(self.calls, ["broken"])
        self.assertEqual(self.closed, ["broken"])

    def test_success_and_empty_stream(self):
        self.assertIn("[DONE]", self.client.get("/stream/ok").text)
        self.assertEqual(self.client.get("/stream/empty").status_code, 502)

    def test_non_stream_status_and_header(self):
        r = self.client.get("/normal")
        self.assertEqual(r.status_code, 429)
        self.assertEqual(r.headers["Retry-After"], "42")


if __name__ == "__main__":
    unittest.main()
