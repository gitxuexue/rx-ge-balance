"""Actual admin routers/auth/session boundary with isolated synthetic services."""
import ast
import asyncio
from contextlib import asynccontextmanager, ExitStack
import datetime
import importlib.util
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app.handler.error_handler import ProviderFailure
from app.core.log_privacy import credential_ref, is_key_ref, telemetry_ref

ROOT = Path(__file__).resolve().parents[1]
ADMIN = "synthetic-admin"
CLIENT = "synthetic-client"
KEY = "synthetic-provider-key"
ORIGIN = {"Origin": "https://testserver"}


def module(name, **attrs):
    mod = ModuleType(name)
    mod.__dict__.update(attrs)
    return mod


def load(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def compile_nodes(path, names, namespace):
    tree = ast.parse((ROOT / path).read_text())
    selected = [node for node in tree.body if getattr(node, "name", None) in names]
    exec(compile(ast.Module(body=selected, type_ignores=[]), path, "exec"), namespace)


class SettingsFixture(BaseModel):
    AUTH_TOKEN: str = ADMIN
    ALLOWED_TOKENS: list[str] = [CLIENT]
    API_KEYS: list[str] = [KEY]
    VERTEX_API_KEYS: list[str] = []
    ADMIN_SESSION_EXPIRE: int = 300
    ADMIN_COOKIE_SECURE: bool = False
    API_CORS_ORIGINS: list[str] = ["https://client.example", "*"]
    URL_NORMALIZATION_ENABLED: bool = True
    LOG_LEVEL: str = "INFO"
    TEST_MODEL: str = "fixture"


class TemplatesFixture:
    def TemplateResponse(self, request, name, context):
        if name == "auth.html":
            return HTMLResponse('<form method="post" action="/auth"><input name="auth_token"><button>Sign in</button></form>')
        return HTMLResponse('<h1>Management</h1><form method="post" action="/logout"><button>Sign out</button></form>')


class ProxyResult(BaseModel):
    success: bool = True


class AdminFixture:
    """Load actual route modules; all provider, persistence and scheduler operations are mocks."""
    def __init__(self, stack, templates=None):
        self.settings = SettingsFixture()
        self.key_manager = SimpleNamespace(
            get_keys_by_status=AsyncMock(return_value={"valid_keys": {KEY: 0}, "invalid_keys": {}}),
            get_all_keys_with_fail_count=AsyncMock(return_value={"valid_keys": {KEY: 0}, "invalid_keys": {}}),
            reset_key_failure_count=AsyncMock(return_value=True),
        )
        self.manager_dep = AsyncMock(return_value=self.key_manager)

        async def get_manager():
            return await self.manager_dep()

        self.chat = SimpleNamespace(generate_content=AsyncMock(return_value={"candidates": [1]}))

        async def get_chat():
            return self.chat

        self.log = Mock()
        log_funcs = dict.fromkeys(("get_security_logger", "get_main_logger", "get_config_routes_logger",
            "get_log_routes_logger", "get_scheduler_routes", "get_stats_logger", "get_update_logger"), lambda: self.log)
        self.config_get = AsyncMock(side_effect=lambda: {**self.settings.model_dump(), "AUTH_TOKEN": ""})

        async def update(data):
            for key, value in data.items():
                setattr(self.settings, key, value)
            return await self.config_get()

        self.config_update = AsyncMock(side_effect=update)
        self.scheduler_start, self.scheduler_stop = Mock(), Mock()
        self.error_service = SimpleNamespace(process_get_error_logs=AsyncMock(return_value={"logs": [], "total": 0}),
                                             process_delete_all_error_logs=AsyncMock())
        self.stats = SimpleNamespace(
            get_api_usage_stats=AsyncMock(return_value={name: {"total": 0, "success": 0, "failure": 0}
                    for name in ("calls_1m", "calls_1h", "calls_24h", "calls_month")}),
            get_api_call_details=AsyncMock(return_value=[]), get_key_call_details=AsyncMock(return_value=[]),
            get_key_usage_details_last_24h=AsyncMock(return_value={}), get_attention_keys_last_24h=AsyncMock(return_value=[]),
        )
        self.update_check = AsyncMock(return_value=(False, "fixture", None))
        config_stub = SimpleNamespace(get_config=self.config_get, update_config=self.config_update, reset_config=AsyncMock(),
                                     delete_key=AsyncMock(), delete_selected_keys=AsyncMock(), fetch_ui_models=AsyncMock())
        key_type = type("KeyManager", (), {})
        chat_type = type("GeminiChatService", (), {})
        stack.enter_context(patch.dict(sys.modules, {
            "app.config.config": module("app.config.config", settings=self.settings),
            "app.log.logger": module("app.log.logger", Logger=Mock(), **log_funcs),
            "app.service.key.key_manager": module("app.service.key.key_manager", KeyManager=key_type, get_key_manager_instance=get_manager),
            "app.service.chat.gemini_chat_service": module("app.service.chat.gemini_chat_service", GeminiChatService=chat_type),
            "app.router.gemini_routes": module("app.router.gemini_routes", get_chat_service=get_chat, get_key_manager=get_manager),
            "app.service.config.config_service": module("app.service.config.config_service", ConfigService=config_stub),
            "app.service.proxy.proxy_check_service": module("app.service.proxy.proxy_check_service", get_proxy_check_service=Mock(), ProxyCheckResult=ProxyResult),
            "app.scheduler.scheduled_tasks": module("app.scheduler.scheduled_tasks", start_scheduler=self.scheduler_start, stop_scheduler=self.scheduler_stop),
            "app.service.error_log": module("app.service.error_log", error_log_service=self.error_service),
            "app.service.stats.stats_service": module("app.service.stats.stats_service", StatsService=lambda: self.stats),
            "app.service.update.update_service": module("app.service.update.update_service", check_for_updates=self.update_check),
            "app.utils.helpers": module("app.utils.helpers", redact_key_for_logging=lambda x: "redacted", get_current_version=lambda: "fixture"),
        }))
        self.security = load("app.core.security", "app/core/security.py")
        app = self.app = FastAPI()
        for name in ("admin_key_routes", "key_routes", "config_routes", "error_log_routes", "scheduler_routes", "stats_routes", "version_routes"):
            mod = load("rx_" + name, "app/router/" + name + ".py")
            app.include_router(mod.router)
        namespace = dict(FastAPI=FastAPI, Depends=Depends, Request=Request, HTTPException=HTTPException,
                         Body=Body, Query=Query, is_key_ref=is_key_ref, telemetry_ref=telemetry_ref, settings=self.settings,
                         HTMLResponse=HTMLResponse, RedirectResponse=RedirectResponse, templates=templates or TemplatesFixture(),
                         logger=self.log, get_key_manager_instance=get_manager, StatsService=lambda: self.stats)
        namespace.update({name: getattr(self.security, name) for name in (
            "ADMIN_COOKIE", "admin_cookie_secure", "attach_admin_cookie", "has_admin_session",
            "require_admin_session", "require_same_origin", "revoke_admin_session",
            "check_login_rate", "clear_login_failures", "record_login_failure")})
        compile_nodes("app/router/routes.py", {"setup_page_routes", "setup_api_stats_routes"}, namespace)
        namespace["setup_page_routes"](app)
        namespace["setup_api_stats_routes"](app)
        service = self.security.SecurityService()

        @app.get("/v1/models")
        async def client_models(token=Depends(service.verify_authorization)):
            return {"models": []}

        @app.get("/v1/keys/list")
        async def admin_bearer(token=Depends(service.verify_auth_token)):
            return {"keys": []}

        load("app.middleware.smart_routing_middleware", "app/middleware/smart_routing_middleware.py")
        middlewares = load("rx_middleware", "app/middleware/middleware.py")
        middlewares.setup_middlewares(app)


class AdminBoundary(unittest.TestCase):
    def setUp(self):
        self.stack = self.enterContext(ExitStack())
        self.fx = AdminFixture(self.stack)
        self.client = self.enterContext(TestClient(self.fx.app, base_url="https://testserver", follow_redirects=False))

    def login(self, token=ADMIN):
        return self.client.post("/auth", headers=ORIGIN, data={"auth_token": token})

    def test_admin_routes_fail_closed_before_services(self):
        # Both obsolete raw-token cookies and ordinary client credentials are rejected.
        self.client.cookies.set("auth_token", ADMIN)
        cases = (
            ("GET", "/api/config", None), ("PUT", "/api/config", {}),
            ("GET", "/api/keys", None), ("GET", "/api/keys/all", None),
            ("GET", "/api/logs/errors", None), ("DELETE", "/api/logs/errors/all", None),
            ("POST", "/api/scheduler/start", None), ("GET", "/api/stats/details?period=1h", None),
            ("GET", "/api/key-usage-details/fixture", None), ("GET", "/api/version/check", None),
            ("POST", "/gemini/v1beta/verify-key", {"key": KEY}),
            ("POST", "/gemini/v1beta/verify-selected-keys", {"keys": [KEY]}),
            ("POST", "/gemini/v1beta/reset-fail-count", {"key": KEY}),
            ("POST", "/gemini/v1beta/reset-selected-fail-counts", {"keys": [KEY]}),
            ("POST", "/gemini/v1beta/reset-all-fail-counts", None),
        )
        for method, url, body in cases:
            with self.subTest(url=url):
                r = self.client.request(method, url, headers={**ORIGIN, "Authorization": f"Bearer {CLIENT}"}, json=body)
                self.assertEqual(r.status_code, 401, r.text)
        self.fx.manager_dep.assert_not_awaited()
        self.fx.chat.generate_content.assert_not_awaited()
        self.fx.config_get.assert_not_awaited()
        self.fx.error_service.process_delete_all_error_logs.assert_not_awaited()
        self.fx.scheduler_start.assert_not_called()
        self.fx.update_check.assert_not_awaited()
        self.assertEqual(self.client.get("/keys").status_code, 302)

    def test_identity_separation_and_secure_cookie(self):
        self.assertEqual(self.login(CLIENT).headers["location"], "/?error=1")
        self.assertEqual(self.client.get("/v1/models", headers={"Authorization": f"Bearer {CLIENT}"}).status_code, 200)
        self.assertEqual(self.client.get("/v1/models", headers={"Authorization": f"Bearer {ADMIN}"}).status_code, 401)
        self.assertEqual(self.client.get("/v1/keys/list", headers={"Authorization": f"Bearer {CLIENT}"}).status_code, 401)
        self.assertEqual(self.client.get("/v1/keys/list", headers={"Authorization": f"Bearer {ADMIN}"}).status_code, 200)
        self.fx.settings.AUTH_TOKEN = CLIENT  # old shared/implicitly inherited admin
        self.assertEqual(self.login(CLIENT).headers["location"], "/?error=1")
        self.fx.settings.AUTH_TOKEN = ADMIN
        r = self.login()
        self.assertEqual(r.headers["location"], "/keys")
        current_cookie = next(x for x in r.headers.get_list("set-cookie") if x.startswith("rx_admin_session="))
        self.assertNotIn(ADMIN, current_cookie)
        for flag in ("HttpOnly", "Secure", "SameSite=strict", "Max-Age=300"):
            self.assertIn(flag, current_cookie)
        self.assertEqual(self.client.get("/keys").status_code, 200)
        self.assertEqual(self.client.get("/api/config").json()["AUTH_TOKEN"], "")
        self.assertEqual(self.client.get("/api/config").headers["cache-control"], "no-store")

    def test_csrf_and_logout_revoke_even_with_valid_cookie(self):
        self.assertEqual(self.client.post("/auth", headers={"Origin":"https://evil.example"}, data={"auth_token":ADMIN}).status_code, 403)
        self.login()
        for origin in ({}, {"Origin":"null"}, {"Origin":"https://evil.example"}, {"Origin":"https://testserver:91"}):
            self.assertEqual(self.client.post("/api/scheduler/start", headers=origin).status_code, 403)
            self.assertEqual(self.client.delete("/api/logs/errors/all", headers=origin).status_code, 403)
            self.assertEqual(self.client.post("/logout", headers=origin).status_code, 403)
        self.fx.scheduler_start.assert_not_called()
        self.fx.error_service.process_delete_all_error_logs.assert_not_awaited()
        self.assertEqual(self.client.post("/api/scheduler/start", headers=ORIGIN).status_code, 200)
        old = self.client.cookies.get("rx_admin_session")
        self.assertEqual(self.client.post("/logout", headers=ORIGIN).status_code, 303)
        self.client.cookies.set("rx_admin_session", old)
        self.assertEqual(self.client.get("/api/config").status_code, 401)

    def test_login_throttle_expires_server_side(self):
        with patch.object(self.fx.security, "monotonic", return_value=100.0):
            for _ in range(8):
                self.assertEqual(self.login("wrong").status_code, 303)
            limited = self.login()
            self.assertEqual(limited.status_code, 429)
            self.assertGreater(int(limited.headers["retry-after"]), 0)
        with patch.object(self.fx.security, "monotonic", return_value=401.0):
            self.assertEqual(self.login().headers["location"], "/keys")

    def test_cookie_server_expiry_and_admin_rotation(self):
        with patch.object(self.fx.security, "monotonic", return_value=100.0):
            self.login()
            old = self.client.cookies.get("rx_admin_session")
            self.assertEqual(self.client.get("/api/config").status_code, 200)
        with patch.object(self.fx.security, "monotonic", return_value=401.0):
            self.assertEqual(self.client.get("/api/config").status_code, 401)
        self.client.cookies.clear()
        self.login()
        old = self.client.cookies.get("rx_admin_session")
        r = self.client.put("/api/config", headers=ORIGIN, json={"AUTH_TOKEN": CLIENT})
        self.assertEqual(r.status_code, 400)
        self.fx.config_update.assert_not_awaited()
        r = self.client.put("/api/config", headers=ORIGIN, json={"AUTH_TOKEN": "synthetic-new-admin"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertNotEqual(old, self.client.cookies.get("rx_admin_session"))
        self.assertEqual(r.json()["AUTH_TOKEN"], "")
        self.assertEqual(self.client.get("/api/config").status_code, 200)
        with TestClient(self.fx.app, base_url="https://testserver", cookies={"rx_admin_session":old}) as previous:
            self.assertEqual(previous.get("/api/config").status_code, 401)
        r = self.client.put("/api/config", headers=ORIGIN, json={"AUTH_TOKEN": ""})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.fx.settings.AUTH_TOKEN, "synthetic-new-admin")

    def test_key_management_requires_known_keys_and_never_replays(self):
        self.login()
        self.assertEqual(self.client.post("/gemini/v1beta/verify-key", headers=ORIGIN, json={"key":"unknown"}).status_code, 404)
        self.assertEqual(self.client.post("/gemini/v1beta/verify-selected-keys", headers=ORIGIN, json={"keys":[KEY,"unknown"]}).status_code, 404)
        self.fx.chat.generate_content.assert_not_awaited()
        self.fx.chat.generate_content.side_effect = ProviderFailure(429, "10")
        r = self.client.post("/gemini/v1beta/verify-selected-keys", headers=ORIGIN, json={"keys":[KEY,KEY]})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["failed_keys"][KEY]["error_code"], 429)
        self.fx.chat.generate_content.assert_awaited_once()
        self.fx.key_manager.reset_key_failure_count.assert_not_awaited()
        r = self.client.post("/gemini/v1beta/reset-fail-count", headers=ORIGIN, json={"key":KEY})
        self.assertEqual(r.status_code, 200)
        self.fx.key_manager.reset_key_failure_count.assert_awaited_once_with(KEY)

    def test_telemetry_references_not_raw_keys_in_urls(self):
        self.login()
        ref = credential_ref(KEY)
        self.assertEqual(self.client.get("/api/stats/key-details", params={"key":KEY,"period":"1h"}).status_code, 400)
        self.assertEqual(self.client.get("/api/logs/errors", params={"key_search":KEY}).status_code, 400)
        self.assertEqual(self.client.get("/api/key-usage-details/" + KEY).status_code, 400)
        self.assertEqual(self.client.post("/api/stats/key-details", headers=ORIGIN,
                                          json={"key":KEY,"period":"1h"}).status_code, 200)
        self.fx.stats.get_key_call_details.assert_awaited_once_with(ref, "1h")
        response = self.client.post("/gemini/v1beta/verify-selected-keys", headers=ORIGIN, json={"keys":[ref, KEY]})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["successful_keys"], [ref])
        self.assertNotIn(KEY, response.text)
        self.fx.chat.generate_content.assert_awaited_once()
        self.assertEqual(self.fx.chat.generate_content.await_args.args[-1], KEY)

    def test_explicit_cors_no_cookies_and_unknown_origin_denied(self):
        for origin, expected in (("https://client.example", True), ("https://evil.example", False)):
            r = self.client.options("/v1/models", headers={"Origin":origin, "Access-Control-Request-Method":"GET",
                                                           "Access-Control-Request-Headers":"authorization"})
            self.assertEqual("access-control-allow-origin" in r.headers, expected)
            self.assertNotIn("access-control-allow-credentials", r.headers)
            if expected:
                self.assertEqual(r.headers["access-control-allow-origin"], origin)


@unittest.skipUnless(importlib.util.find_spec("jinja2"), "Jinja2 is required for template rendering")
class RealAdminTemplate(unittest.TestCase):
    def test_production_templates_render_with_current_fastapi(self):
        from fastapi.templating import Jinja2Templates
        with ExitStack() as stack:
            templates = Jinja2Templates(directory=str(ROOT / "app/templates"))
            templates.env.globals["static_url"] = lambda path: "/static/" + path
            fixture = AdminFixture(stack, templates=templates)
            client = stack.enter_context(TestClient(fixture.app, base_url="https://testserver", follow_redirects=False))
            self.assertEqual(client.get("/").status_code, 200)
            self.assertEqual(client.post("/auth", headers=ORIGIN, data={"auth_token":ADMIN}).status_code, 303)
            for path in ("/keys", "/config", "/logs"):
                result = client.get(path)
                self.assertEqual(result.status_code, 200)
                self.assertIn('action="/logout"', result.text)
                self.assertIn('RX Balance', result.text)
                self.assertIn('css/rx-console.css', result.text)
                self.assertIn(f'href="{path}" aria-current="page"', result.text)
                self.assertNotIn('cdn.jsdelivr.net', result.text)
                self.assertNotIn('cdnjs.cloudflare.com', result.text)
                self.assertNotIn('linux.do/user_avatar', result.text)
                self.assertNotIn('snailyp/gemini-balance', result.text)
            self.assertIn('vendor/chartjs/chart.umd.js', client.get("/keys").text)
            self.assertIn('vendor/fontawesome/css/all.min.css', client.get("/keys").text)
            for relative in ('vendor/chartjs/chart.umd.js','vendor/fontawesome/css/all.min.css','icons/rx-mark.svg'):
                self.assertTrue((ROOT / "app/static" / relative).is_file())
            service_worker = (ROOT / "app/static/service-worker.js").read_text()
            self.assertNotIn("respondWith", service_worker)
            self.assertIn("registration.unregister()", service_worker)
            fixture.update_check.assert_not_awaited()
            logs = client.get("/logs").text
            self.assertIn("凭据编号", logs)
            self.assertNotIn('id="modalRequestMsg"', logs)
            editor = client.get("/config").text
            self.assertNotIn('id="ERROR_LOG_RECORD_REQUEST_BODY"', editor)
            fixture.stats.get_api_usage_stats.side_effect = RuntimeError("synthetic-db-failure")
            result = client.get("/keys")
            self.assertEqual(result.status_code, 200)
            self.assertIn("统计暂不可用", result.text)


class ConfigTransaction(unittest.IsolatedAsyncioTestCase):
    async def test_legacy_admin_recovery_requires_distinct_startup_credential(self):
        namespace = {}
        compile_nodes("app/config/config.py", {"_select_admin_credential"}, namespace)
        choose = namespace["_select_admin_credential"]
        self.assertEqual(choose(CLIENT, CLIENT, [CLIENT]), "")
        self.assertEqual(choose(CLIENT, ADMIN, [CLIENT]), ADMIN)
        self.assertEqual(choose("", ADMIN, [CLIENT]), ADMIN)
        self.assertEqual(choose("stored-admin", ADMIN, [CLIENT]), "stored-admin")

    async def test_failed_persistence_does_not_activate_new_admin(self):
        settings = SettingsFixture()
        @asynccontextmanager
        async def transaction():
            yield
        stmt = Mock()
        stmt.values.return_value = stmt
        db = SimpleNamespace(transaction=transaction, execute=AsyncMock(side_effect=RuntimeError("synthetic-secret-write-failure")))
        ns = dict(asyncio=asyncio, datetime=datetime, json=json, settings=settings, ConfigSettings=SettingsFixture,
                  get_all_settings=AsyncMock(return_value=[]), database=db, Settings=Mock(),
                  insert=Mock(return_value=stmt), update=Mock(return_value=stmt), logger=Mock())
        # Extract only actual config methods, avoiding real DB dependencies.
        tree = ast.parse((ROOT / "app/service/config/config_service.py").read_text())
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "ConfigService")
        cls.body = [n for n in cls.body if isinstance(n, ast.Assign) or getattr(n, "name", "") in ("get_config", "update_config", "_apply_config")]
        exec(compile(ast.Module(body=[cls], type_ignores=[]), "config_fixture", "exec",
                     flags=__import__("__future__").annotations.compiler_flag), ns)
        service = ns["ConfigService"]
        self.assertEqual((await service.get_config())["AUTH_TOKEN"], "")
        with self.assertRaises(RuntimeError):
            await service.update_config({"AUTH_TOKEN":"new-admin"})
        self.assertEqual(settings.AUTH_TOKEN, ADMIN)
        self.assertNotIn("synthetic-secret-write-failure", str(ns["logger"].mock_calls))
