"""Real ephemeral SQLite privacy and stats contracts; never use a configured DB."""
import importlib.util
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

from app.core.log_privacy import credential_ref, is_key_ref, safe_model, telemetry_ref

ROOT = Path(__file__).resolve().parents[1]
KEY = "synthetic-provider-key-secret"
REF = credential_ref(KEY)
REMOVED = "synthetic-removed-key"


def module(name, **attrs):
    obj = ModuleType(name)
    obj.__dict__.update(attrs)
    return obj


def load(name, source):
    spec = importlib.util.spec_from_file_location(name, ROOT / source)
    obj = importlib.util.module_from_spec(spec)
    sys.modules[name] = obj
    spec.loader.exec_module(obj)
    return obj


class ReferenceContract(unittest.TestCase):
    def test_reference_is_stable_not_reusable_and_model_labels_are_bounded(self):
        settings = SimpleNamespace(API_KEYS=[KEY], VERTEX_API_KEYS=[], AUTH_TOKEN="synthetic-admin",
                                   ALLOWED_TOKENS=["gemini-secret"])
        self.assertTrue(is_key_ref(REF))
        self.assertEqual(telemetry_ref(REF, settings), REF)
        self.assertEqual(telemetry_ref(KEY, settings), REF)
        self.assertNotEqual(credential_ref(REF), REF)
        with self.assertRaises(ValueError):
            telemetry_ref("unknown-secret", settings)
        for value in ("gemini-secret", "gemini-sk-secret", "https://evil.invalid", "<script>alert(1)</script>"):
            self.assertEqual(safe_model(value, settings), "other-model")
        self.assertEqual(safe_model("gemini-2.5-flash", settings), "gemini-2.5-flash")


@unittest.skipUnless(all(importlib.util.find_spec(name) for name in ("sqlalchemy", "databases", "aiosqlite")),
                     "SQLAlchemy/databases/aiosqlite are required for real SQLite regression")
class SQLiteLogPrivacy(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import declarative_base
        from databases import Database

        temp = self.enterContext(tempfile.TemporaryDirectory(prefix="rx-log-test-"))
        path = str(Path(temp) / "fixture.sqlite")
        self.engine = create_engine("sqlite:///" + path)
        self.addCleanup(self.engine.dispose)
        database = self.database = Database("sqlite+aiosqlite:///" + path)
        base = declarative_base()
        self.settings = SimpleNamespace(API_KEYS=[KEY], VERTEX_API_KEYS=[], PAID_KEY="", AUTH_TOKEN="synthetic-admin",
                                        ALLOWED_TOKENS=["synthetic-client"], LOG_LEVEL="INFO")
        self.enterContext(patch.dict(sys.modules, {
            "app.config.config": module("app.config.config", settings=self.settings),
            "app.database.connection": module("app.database.connection", database=database, Base=base),
        }))
        self.models = load("app.database.models", "app/database/models.py")
        self.services = load("rx_real_database_services", "app/database/services.py")
        self.stats = load("rx_real_stats_service", "app/service/stats/stats_service.py").StatsService()
        base.metadata.create_all(self.engine)
        await database.connect()
        self.addAsyncCleanup(database.disconnect)

    async def test_new_writes_keep_reference_and_status_only(self):
        from sqlalchemy import select
        self.assertTrue(await self.services.add_error_log(
            gemini_key=KEY, model_name="gemini-2.5-flash", error_type="gemini-chat-stream",
            error_log="synthetic raw provider error: " + KEY, error_code=429,
            request_msg={"prompt": "synthetic private content", "authorization": KEY},
        ))
        self.assertTrue(await self.services.add_request_log("gemini-2.5-flash", KEY, False, 429, 9))
        row = dict(await self.database.fetch_one(select(self.models.ErrorLog)))
        self.assertEqual(row["gemini_key"], REF)
        self.assertEqual(row["error_log"], "Rate limit reached")
        self.assertIsNone(row["request_msg"])
        self.assertNotIn(KEY, str(row))
        record = dict(await self.database.fetch_one(select(self.models.RequestLog)))
        self.assertEqual(record["api_key"], REF)
        self.assertNotIn(KEY, str(record))

    async def test_legacy_projection_never_retrieves_body_and_does_not_rewrite(self):
        from sqlalchemy import insert, select
        from unittest.mock import AsyncMock
        now = datetime.now()
        await self.database.execute(insert(self.models.ErrorLog).values(
            gemini_key=KEY, model_name="<script>private</script>", error_type="gemini-chat-stream",
            error_log="legacy-sensitive-error", request_msg={"prompt":"legacy-private-prompt"},
            error_code=401, request_time=now,
        ))
        original_fetch = self.database.fetch_one
        with patch.object(self.database, "fetch_one", AsyncMock(wraps=original_fetch)) as fetch:
            detail = await self.services.get_error_log_details(1)
            query = str(fetch.call_args.args[0])
            self.assertNotIn("t_error_logs.request_msg", query)
            self.assertNotIn("t_error_logs.error_log", query)
        self.assertEqual(detail["gemini_key"], REF)
        self.assertEqual(detail["model_name"], "other-model")
        self.assertEqual(detail["error_log"], "Authentication failed")
        self.assertIsNone(detail["request_msg"])
        self.assertNotIn("legacy-private", str(detail))
        self.assertEqual(len(await self.services.get_error_logs(key_search=REF)), 1)
        self.assertEqual(await self.services.get_error_logs_count(key_search=REF), 1)
        self.assertEqual((await self.services.find_error_log_by_info(REF, now, 401))["id"], 1)
        self.assertIsNone(await self.services.find_error_log_by_info(REF, now, 429))
        self.assertEqual(await self.services.get_error_logs(error_search="legacy-sensitive-error"), [])
        raw = dict(await self.database.fetch_one(select(self.models.ErrorLog)))
        self.assertEqual(raw["gemini_key"], KEY)
        self.assertEqual(raw["request_msg"], {"prompt":"legacy-private-prompt"})

    async def test_statistics_merge_legacy_and_reference_and_respect_terminal_outcome(self):
        from sqlalchemy import insert
        now = datetime.now()
        await self.database.execute(insert(self.models.RequestLog).values(
            api_key=KEY, model_name="gemini-2.5-flash", request_time=now,
            is_success=False, status_code=429, latency_ms=10
        ))
        await self.services.add_request_log("gemini-2.5-flash", KEY, False, 429, 15, now)
        await self.services.add_request_log("gemini-2.5-flash", KEY, False, 200, 15, now)
        await self.services.add_request_log("gemini-2.5-flash", KEY, False, None, 15, now)
        await self.services.add_request_log("gemini-2.5-flash", KEY, True, 200, 15, now)
        await self.services.add_request_log("gemini-1.5-flash", REMOVED, True, 200, 8, now)
        attention = await self.stats.get_attention_keys_last_24h({KEY})
        self.assertEqual(attention, [{"key": REF, "count": 2, "status_code": 429}])
        details = await self.stats.get_key_call_details(REF, "1h")
        self.assertEqual(len(details), 5)
        self.assertTrue(all(item["key"] == REF for item in details))
        self.assertEqual(sum(item["status"] == "success" for item in details), 1)
        self.assertNotIn(KEY, str(details))
        self.assertEqual(await self.stats.get_key_usage_details_last_24h(REF), {"gemini-2.5-flash":5})
        self.assertEqual(await self.stats.get_calls_in_last_hours(1), {"total":6,"success":2,"failure":4})
        all_details = await self.stats.get_api_call_details("1h")
        self.assertEqual(len(all_details), 6)
        self.assertNotIn(REMOVED, str(all_details))
