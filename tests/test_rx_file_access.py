"""Two-client file boundary tests using the actual routes/services and synthetic provider."""
import ast
import datetime as datetime_module
import time
from datetime import datetime, timedelta, timezone
from enum import Enum
import importlib.util
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.core.file_access import (
    file_names, owner_candidates, owner_id, owned_record, reject_file_references, resolve_file_key,
    validate_upload_url,
)

ROOT = Path(__file__).resolve().parents[1]
BASE = "https://generativelanguage.googleapis.com/v1beta"
PROVIDER_UPLOAD = "https://generativelanguage.googleapis.com/upload/v1beta/files?upload_id=provider-capability&key=provider-secret"
ALICE = "synthetic-alice"
BOB = "synthetic-bob"


class FileState(Enum):
    PROCESSING = "PROCESSING"
    ACTIVE = "ACTIVE"
    FAILED = "FAILED"


def module(name, **attrs):
    mod = ModuleType(name)
    mod.__dict__.update(attrs)
    return mod


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def file_record(name="files/sample", owner=owner_id(ALICE), key="provider-secret"):
    now = datetime.now(timezone.utc)
    return dict(name=name, user_token=owner, api_key=key, state=FileState.ACTIVE,
                mime_type="text/plain", size_bytes=3, uri=BASE + "/" + name,
                create_time=now, update_time=now, expiration_time=now + timedelta(hours=1))


def provider_file(name="files/sample"):
    record = file_record(name)
    result = {
        "name": name, "uri": record["uri"], "mimeType": "text/plain", "sizeBytes": "3",
        "state": "ACTIVE",
    }
    result.update({field: record[key].isoformat() for field, key in (
        ("createTime", "create_time"), ("updateTime", "update_time"), ("expirationTime", "expiration_time")
    )})
    return result


class ReferenceBoundary(unittest.IsolatedAsyncioTestCase):
    def test_owner_fingerprint_cannot_be_used_as_client_token(self):
        self.assertNotIn(ALICE, owner_id(ALICE))
        self.assertNotIn(owner_id(ALICE), owner_candidates(owner_id(ALICE)))
        self.assertEqual(owned_record(file_record(owner=ALICE), ALICE)["name"], "files/sample")
        for owner in (None, "", owner_id(BOB), BOB):
            with self.assertRaises(HTTPException) as ctx:
                owned_record(file_record(owner=owner), ALICE)
            self.assertEqual(ctx.exception.status_code, 404)

    async def test_every_reference_owned_and_same_provider_key(self):
        records = {
            "files/sample": file_record(),
            "files/second": file_record("files/second", owner_id(BOB)),
        }
        lookup = AsyncMock(side_effect=lambda name, _token: records.get(name))
        def payload(*names):
            return {"contents": [{"parts": [{"fileData": {"fileUri": BASE + "/" + name}} for name in names]}]}
        self.assertEqual(await resolve_file_key(payload("files/sample"), BASE, "fallback", ALICE, lookup), "provider-secret")
        for names in (("files/sample", "files/second"), ("files/missing",)):
            with self.assertRaises(HTTPException) as exc:
                await resolve_file_key(payload(*names), BASE, "fallback", ALICE, lookup)
            self.assertEqual(exc.exception.status_code, 404)
        records["files/second"] = file_record("files/second", owner_id(ALICE), "another-provider-key")
        with self.assertRaises(HTTPException) as exc:
            await resolve_file_key(payload("files/sample", "files/second"), BASE, "fallback", ALICE, lookup)
        self.assertEqual(exc.exception.status_code, 400)
        records["files/sample"]["expiration_time"] = datetime.now(timezone.utc) - timedelta(seconds=1)
        with self.assertRaises(HTTPException):
            await resolve_file_key(payload("files/sample"), BASE, "fallback", ALICE, lookup)
        with self.assertRaises(HTTPException):
            await resolve_file_key(payload("files/second"), BASE, "fallback", None, lookup)

    async def test_native_chat_methods_check_owner_before_provider(self):
        # Exercise actual service methods without initializing DB/SDK.
        tree = ast.parse((ROOT / "app/service/chat/gemini_chat_service.py").read_text())
        record = file_record(owner=owner_id(BOB))
        req = SimpleNamespace(model_dump=lambda: {"contents": [{"parts": [
            {"fileData": {"fileUri": BASE + "/files/sample"}}
        ]}]})
        provider = SimpleNamespace(generate_content=AsyncMock(), count_tokens=AsyncMock(),
                                   stream_generate_content=Mock())
        svc = SimpleNamespace(api_client=provider, key_manager=SimpleNamespace(ensure_gemini_key=AsyncMock()))
        for method in ("generate_content", "count_tokens", "stream_generate_content"):
            node = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == method)
            namespace = dict(
                resolve_file_key=resolve_file_key, settings=SimpleNamespace(BASE_URL=BASE),
                get_owned_file_record_by_name=AsyncMock(return_value=record),
                datetime=datetime_module, time=time, json=json, logger=Mock()
            )
            exec(compile(ast.Module(body=[node], type_ignores=[]), method, "exec",
                         flags=__import__("__future__").annotations.compiler_flag), namespace)
            with self.assertRaises(HTTPException) as ctx:
                operation = namespace[method](svc, "demo", req, "fallback", ALICE)
                await (anext(operation) if method.startswith("stream") else operation)
            self.assertEqual(ctx.exception.status_code, 404)
        provider.generate_content.assert_not_called()
        provider.count_tokens.assert_not_called()
        provider.stream_generate_content.assert_not_called()

    async def test_file_reference_syntax_including_system_instruction(self):
        for uri in ("https://other.invalid/v1beta/files/sample", BASE + "/files/sample?key=secret",
                    BASE + "/files/../models", BASE + "/files/sample%2Fother", BASE + "/files/sample/extra"):
            with self.assertRaises(HTTPException):
                file_names({"contents": [{"parts": [{"fileData": {"fileUri": uri}}]}]}, BASE)
        payload = {"systemInstruction": {"parts": {"file_data": {"file_uri": BASE + "/files/sample"}}}}
        self.assertEqual(file_names(payload, BASE), ["files/sample"])
        with self.assertRaises(HTTPException):
            reject_file_references(payload)
        for url in ("http://generativelanguage.googleapis.com/upload/v1beta/files?upload_id=x",
                    "https://generativelanguage.googleapis.com.evil.invalid/upload/v1beta/files?upload_id=x",
                    "https://generativelanguage.googleapis.com@127.0.0.1/upload/v1beta/files?upload_id=x",
                    "https://generativelanguage.googleapis.com/upload/v1beta/files?upload_id=x&upload_id=y"):
            with self.assertRaises(HTTPException):
                validate_upload_url(url)
        self.assertEqual(validate_upload_url(PROVIDER_UPLOAD), PROVIDER_UPLOAD)


class FilesRoutesBoundary(unittest.TestCase):
    def setUp(self):
        self.records = {}
        self.calls = []
        self.fail_binding = False
        self.provider_url = PROVIDER_UPLOAD

        async def create(**record):
            if self.fail_binding:
                raise RuntimeError("backend contains synthetic credentials")
            self.records[record["name"]] = record
            return record

        async def list_records(user_token, **kw):
            return ([r for r in self.records.values() if r["user_token"] in owner_candidates(user_token)], None)

        async def remove(name):
            self.records.pop(name, None)
            return True

        async def scoped_get(name, user_token):
            record = self.records.get(name)
            return record if record and record["user_token"] in owner_candidates(user_token) else None

        db = module("app.database.services", get_owned_file_record_by_name=AsyncMock(side_effect=scoped_get),
                    create_file_record=AsyncMock(side_effect=create), list_file_records=AsyncMock(side_effect=list_records),
                    delete_file_record=AsyncMock(side_effect=remove), update_file_record_state=AsyncMock())
        log = Mock()
        settings = SimpleNamespace(BASE_URL=BASE, AUTH_TOKEN="synthetic-admin",
                                   ALLOWED_TOKENS=[ALICE, BOB], API_KEYS=["provider-secret"], VERTEX_API_KEYS=[])
        async def ensure_key(key):
            if key not in settings.API_KEYS:
                raise HTTPException(status_code=503, detail="File provider credential is no longer available")
            return key
        self.settings = settings
        key_mgr = SimpleNamespace(get_next_working_key=AsyncMock(return_value="provider-secret"),
                                  ensure_gemini_key=AsyncMock(side_effect=ensure_key), note_provider_failure=AsyncMock())
        stubs = {
            "app.config.config": module("app.config.config", settings=settings),
            "app.database": module("app.database", services=db),
            "app.database.services": db,
            "app.database.models": module("app.database.models", FileState=FileState),
            "app.log.logger": module("app.log.logger", get_files_logger=lambda: log, get_security_logger=lambda: log),
            "app.service.client.api_client": module("app.service.client.api_client", GeminiApiClient=Mock()),
            "app.service.key.key_manager": module("app.service.key.key_manager", get_key_manager_instance=AsyncMock(return_value=key_mgr)),
        }
        patcher = patch.dict(sys.modules, stubs)
        patcher.start()
        self.addCleanup(patcher.stop)

        load("app.core.security", "app/core/security.py")
        self.service_module = load("app.service.files.files_service", "app/service/files/files_service.py")
        self.handler_module = load("app.service.files.file_upload_handler", "app/service/files/file_upload_handler.py")
        router = load("rx_test_files_routes", "app/router/files_routes.py")
        app = FastAPI()
        app.include_router(router.router)

        def fake_provider(req):
            self.calls.append(req)
            if req.url.path == "/upload/v1beta/files":
                if req.headers.get("x-goog-upload-command") == "start":
                    return httpx.Response(200, headers={"x-goog-upload-url": self.provider_url})
                return httpx.Response(200, json={"file": provider_file()},
                                      headers={"x-goog-upload-status": "final",
                                               "x-goog-upload-url": PROVIDER_UPLOAD,
                                               "set-cookie": "secret-provider-cookie"})
            if req.method == "DELETE":
                return httpx.Response(204)
            return httpx.Response(200, json=provider_file(req.url.path.split("/v1beta/")[-1]))

        transport = httpx.MockTransport(fake_provider)
        actual_client = httpx.AsyncClient
        def synthetic_client(**kw):
            return actual_client(transport=transport, **kw)
        for mod in (self.service_module, self.handler_module):
            patcher = patch.object(mod, "AsyncClient", side_effect=synthetic_client)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.db = db
        self.log = log
        self.client = self.enterContext(TestClient(app))

    def auth(self, token):
        return {"x-goog-api-key": token}

    def start(self, token=ALICE, prefix=""):
        response = self.client.post(prefix + "/upload/v1beta/files", headers={
            **self.auth(token), "x-goog-upload-protocol": "resumable",
            "x-goog-upload-command": "start", "x-goog-upload-header-content-length": "3",
        }, json={"file": {"displayName": "sample"}})
        return response

    def complete(self, url, token):
        return self.client.post(url, headers={**self.auth(token), "x-goog-upload-command": "upload, finalize"}, content=b"abc")

    def test_resumable_upload_owner_and_opaque_session(self):
        start = self.start()
        self.assertEqual(start.status_code, 200, start.text)
        url = start.headers["x-goog-upload-url"]
        self.assertEqual(urlsplit(url).netloc, "testserver")
        self.assertNotIn("provider-capability", url)
        self.assertNotIn("provider-secret", url)
        self.assertNotIn(ALICE, url)
        self.assertEqual(self.complete(url, BOB).status_code, 404)
        self.assertEqual(self.client.get(url, headers=self.auth(BOB)).status_code, 404)
        self.assertEqual(self.client.post(url, content=b"abc").status_code, 401)
        self.assertEqual(len(self.calls), 1)
        final = self.complete(url, ALICE)
        self.assertEqual(final.status_code, 200, final.text)
        self.assertNotIn("x-goog-upload-url", final.headers)
        self.assertNotIn("set-cookie", final.headers)
        self.assertEqual(self.records["files/sample"]["user_token"], owner_id(ALICE))
        self.assertEqual(self.complete(url, ALICE).status_code, 404)
        self.assertEqual(len(self.calls), 2)
        self.assertNotIn("provider-secret", str(self.log.mock_calls))
        self.assertNotIn(ALICE, str(self.log.mock_calls))

    def test_other_client_cannot_list_get_or_delete(self):
        self.records.update({"files/sample": file_record(),
                             "files/bob": file_record("files/bob", owner_id(BOB)),
                             "files/unbound": file_record("files/unbound", None)})
        for prefix in ("", "/gemini"):
            response = self.client.get(prefix + "/v1beta/files", headers=self.auth(BOB))
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual([r["name"] for r in response.json()["files"]], ["files/bob"])
            for action in (self.client.get, self.client.delete):
                for name in ("sample", "unbound", "unknown"):
                    self.assertEqual(action(prefix + "/v1beta/files/" + name, headers=self.auth(BOB)).status_code, 404)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.client.get("/gemini/v1beta/files/sample", headers=self.auth(ALICE)).status_code, 200)
        self.assertEqual(self.client.delete("/v1beta/files/sample", headers=self.auth(ALICE)).status_code, 200)
        self.assertNotIn("files/sample", self.records)

    def test_expired_upload_and_finalization_failure_are_not_replayed(self):
        start = self.start(prefix="/gemini")
        url = start.headers["x-goog-upload-url"]
        key = urlsplit(url).query.split("=")[1]
        self.service_module._upload_sessions[key]["created_at"] -= timedelta(hours=2)
        self.assertEqual(self.complete(url, ALICE).status_code, 404)
        self.assertEqual(len(self.calls), 1)
        self.fail_binding = True
        url = self.start().headers["x-goog-upload-url"]
        result = self.complete(url, ALICE)
        self.assertEqual(result.status_code, 502)
        self.assertNotIn("synthetic credentials", result.text)
        self.assertEqual(self.complete(url, ALICE).status_code, 404)
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.records, {})

    def test_invalid_provider_upload_location_never_returned_or_followed(self):
        self.provider_url = "http://127.0.0.1/private?upload_id=private"
        response = self.start()
        self.assertEqual(response.status_code, 502)
        self.assertNotIn("x-goog-upload-url", response.headers)
        self.assertEqual(len(self.calls), 1)
