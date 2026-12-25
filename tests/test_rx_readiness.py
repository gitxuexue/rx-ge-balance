"""Targeted lifetime/readiness contract; isolated from real DB and provider calls."""
import ast
import asyncio
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]


def load_function(path, name, namespace):
    """Extract the actual function, leaving unrelated import-time services inert."""
    tree = ast.parse(path.read_text())
    selected = next(node for node in tree.body if getattr(node, "name", None) == name)
    module = ast.Module(body=[selected], type_ignores=[])
    exec(compile(module, str(path), "exec"), namespace)
    return namespace[name]


class ReadinessContract(unittest.TestCase):
    def setup_app(self, core=None, optional=None, scheduler=True):
        scope = {
            "asyncio": asyncio, "asynccontextmanager": asynccontextmanager,
            "FastAPI": FastAPI, "settings": object(), "logger": Mock(),
            "_setup_database_and_config": core or AsyncMock(),
            "_perform_update_check": optional or AsyncMock(),
            "_start_scheduler": Mock(return_value=scheduler),
            "_stop_scheduler": Mock(), "_shutdown_database": AsyncMock(),
        }
        life = load_function(ROOT / "app/core/application.py", "lifespan", scope)
        app = FastAPI(lifespan=life)
        route_scope = {"FastAPI": FastAPI, "Request": Request, "JSONResponse": JSONResponse}
        load_function(ROOT / "app/router/routes.py", "setup_health_routes", route_scope)(app)
        return app, scope

    def test_readiness_before_startup_during_lifetime_and_after_shutdown(self):
        app, scope = self.setup_app()
        self.assertEqual(503, TestClient(app).get("/health").status_code)
        self.assertEqual(200, TestClient(app).get("/health/live").status_code)
        with TestClient(app) as client:
            self.assertEqual(200, client.get("/health").status_code)
            self.assertEqual({"status":"healthy","ready": True,"scheduler":"running"}, client.get("/health").json())
        self.assertFalse(app.state.ready)
        scope["_shutdown_database"].assert_awaited_once()

    def test_failed_core_refuses_to_start_and_still_cleans_up(self):
        core = AsyncMock(side_effect=ValueError("synthetic-secret-error"))
        app, scope = self.setup_app(core=core)
        with self.assertRaisesRegex(RuntimeError, "^Gateway core initialization failed$") as ctx:
            with TestClient(app):
                self.fail("must not serve requests")
        self.assertNotIn("synthetic-secret-error", str(ctx.exception))
        scope["_shutdown_database"].assert_awaited_once()
        self.assertFalse(app.state.ready)
        scope["_start_scheduler"].assert_not_called()

    def test_startup_never_contacts_update_service_and_scheduler_degraded_is_explicit(self):
        optional = AsyncMock(side_effect=OSError("synthetic provider error"))
        app, scope = self.setup_app(optional=optional, scheduler=False)
        with TestClient(app) as client:
            self.assertEqual({"status":"healthy","ready":True,"scheduler":"degraded"}, client.get("/health").json())
        scope["_perform_update_check"].assert_not_called()


if __name__ == "__main__":
    unittest.main()
