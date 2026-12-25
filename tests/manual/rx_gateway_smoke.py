"""Full application smoke test; run after installing requirements, no external network."""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CHECK = r"""
import socket
import sqlite3
def reject(*args, **kwargs):
    raise AssertionError("External network is forbidden in gateway smoke test")
socket.socket.connect = reject
socket.socket.connect_ex = reject
from app.main import app
from fastapi.testclient import TestClient
from app.config.config import settings
assert settings.DATABASE_TYPE == "sqlite" and not settings.API_KEYS
with TestClient(app, base_url="http://testserver", follow_redirects=False) as client:
    origin = {"Origin":"http://testserver"}
    assert client.get("/health").status_code == 200
    assert client.get("/health/live").status_code == 200
    assert client.get("/keys").status_code == 302
    assert client.get("/").status_code == 200
    assert client.post("/auth", headers=origin, data={"auth_token":"synthetic-admin-credential"}).status_code == 303
    for path in ("/keys", "/logs", "/config"):
        response = client.get(path)
        assert response.status_code == 200 and "RX Balance" in response.text
    assert client.get("/api/config").json()["AUTH_TOKEN"] == ""
    auth = {"Authorization":"Bearer synthetic-client-credential"}
    assert client.get("/v1/models", headers=auth).status_code == 503
    assert client.post("/v1/chat/completions",headers=auth,json={"model":"gemini-demo","messages":[{"role":"user","content":"synthetic"}]}).status_code == 503
    assert client.post("/logout",headers=origin).status_code == 303
    assert client.get("/keys").status_code == 302
with sqlite3.connect("data/synthetic-smoke.db") as db:
    assert db.execute("pragma integrity_check").fetchone()[0] == "ok"
print("Full gateway smoke: startup, SQLite, admin UI, fail-closed API, logout passed.")
"""
with tempfile.TemporaryDirectory(prefix="rx-smoke-") as work:
    dest = Path(work)
    shutil.copytree(ROOT / "app", dest / "app", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy2(ROOT / "VERSION", dest / "VERSION")
    home = dest / "home"
    home.mkdir()
    environment = {
        "PATH":os.environ.get("PATH",""),"HOME":str(home),
        "PYTHONPATH":os.pathsep.join([str(dest),*(p for p in sys.path if p and Path(p).is_absolute() and not Path(p).resolve().is_relative_to(ROOT))]),
        "DATABASE_TYPE":"sqlite","SQLITE_DATABASE":"synthetic-smoke.db",
        "AUTH_TOKEN":"synthetic-admin-credential","ALLOWED_TOKENS":'["synthetic-client-credential"]',
        "API_KEYS":"[]","VERTEX_API_KEYS":"[]","PAID_KEY":"",
    }
    if os.name == "nt":
        environment["SYSTEMROOT"] = os.environ.get("SYSTEMROOT",r"C:\Windows")
    subprocess.run([sys.executable,"-c",CHECK],cwd=dest,env=environment,check=True)
