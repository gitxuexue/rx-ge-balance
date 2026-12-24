"""RX branch auth regression. Uses synthetic config and imports no .env."""
import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

from fastapi import HTTPException


class AuthContract(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.settings = types.SimpleNamespace(AUTH_TOKEN="", ALLOWED_TOKENS=[])
        config = types.ModuleType("app.config.config")
        config.settings = self.settings
        log = types.ModuleType("app.log.logger")
        log.get_security_logger = lambda: Mock()
        src = Path(__file__).resolve().parents[1] / "app/core/security.py"
        spec = importlib.util.spec_from_file_location("rx_security_isolated", src)
        self.mod = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"app.config.config": config, "app.log.logger": log}):
            spec.loader.exec_module(self.mod)
        self.service = self.mod.SecurityService()

    async def assert_unauthorized(self, awaitable):
        with self.assertRaises(HTTPException) as ctx:
            await awaitable
        self.assertEqual(401, ctx.exception.status_code)

    async def test_blank_config_fails_closed_across_all_paths(self):
        self.assertFalse(self.mod.verify_auth_token(""))
        self.assertFalse(self.mod.verify_auth_token(None))
        self.settings.ALLOWED_TOKENS = ["", "  "]
        await self.assert_unauthorized(self.service.verify_key(""))
        await self.assert_unauthorized(self.service.verify_authorization("Bearer "))
        await self.assert_unauthorized(self.service.verify_goog_api_key(""))
        await self.assert_unauthorized(self.service.verify_auth_token(""))
        await self.assert_unauthorized(self.service.verify_key_or_goog_api_key("", ""))

    async def test_admin_and_client_routes_are_distinct(self):
        self.settings.AUTH_TOKEN = "demo-admin"
        self.settings.ALLOWED_TOKENS = ["demo-client", "示例-token"]
        self.assertTrue(self.mod.verify_auth_token("demo-admin"))
        self.assertFalse(self.mod.verify_auth_token("demo-client"))
        self.assertEqual("demo-client", await self.service.verify_authorization("Bearer demo-client"))
        self.assertEqual("示例-token", await self.service.verify_key("示例-token"))
        self.assertEqual("demo-admin", await self.service.verify_auth_token("Bearer demo-admin"))
        self.assertEqual("demo-admin", await self.service.verify_auth_token("demo-admin"))
        await self.assert_unauthorized(self.service.verify_auth_token("Bearer demo-client"))

    async def test_exact_bearer_parsing_and_google_header_fallback(self):
        self.settings.ALLOWED_TOKENS = ["demo-client"]
        for header in ("Bearer Bearer demo-client", "Bearer  demo-client", "Basic demo-client", "Bearer demo-client "):
            await self.assert_unauthorized(self.service.verify_authorization(header))
        self.assertEqual("demo-client", await self.service.verify_authorization("bearer demo-client"))
        self.assertEqual("demo-client", await self.service.verify_key_or_goog_api_key(None, "demo-client"))
        await self.assert_unauthorized(self.service.verify_key_or_goog_api_key("bad", None))


if __name__ == "__main__":
    unittest.main()
