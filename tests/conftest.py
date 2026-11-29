"""Test setup: an isolated config (temp data dir, no .env, agents and online sources off)."""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = SERVER_DIR.parent
EXAMPLES = REPO_DIR / "docs" / "research"

_tmp = Path(tempfile.mkdtemp(prefix="ele-test-"))
_cfg = json.loads((SERVER_DIR / "config.json").read_text(encoding="utf-8"))
_cfg["paths"].update({
    "data_dir": str(_tmp), "database": str(_tmp / "test.sqlite3"), "files_dir": str(_tmp / "files"),
    "images_dir": str(_tmp / "images"), "logs_dir": str(_tmp / "logs"), "env_file": "",
})
_cfg["indexer"]["enabled"] = False            # jobs are drained synchronously in tests
_cfg["indexer"]["delay_between_requests_s"] = 0
_cfg["agents"]["enabled"] = False
for src in _cfg["indexer"]["sources"].values():
    src["enabled"] = False
(_tmp / "config.json").write_text(json.dumps(_cfg), encoding="utf-8")

os.environ["ELE_CONFIG"] = str(_tmp / "config.json")
os.environ["ELE_CLIENT_KEY"] = "test-client-key"
import hashlib  # noqa: E402

SU_PASSWORD = "test-su-password"
SU_HASH = hashlib.sha256(SU_PASSWORD.encode()).hexdigest()
os.environ["ELE_SUPERUSER_PASSWORD_HASH"] = SU_HASH
os.environ.pop("ELE_SUPERUSER_PASSWORD", None)
os.environ.pop("OPENROUTER_TOKEN", None)
sys.path.insert(0, str(SERVER_DIR))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


@pytest.fixture(scope="session")
def client():
    from app.main import app

    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="session")
def auth_headers(client):
    from app.auth import compute_mac

    nonce = client.get("/api/auth/challenge").json()["nonce"]
    mac = compute_mac("test-client-key", nonce, "pytest")
    r = client.post("/api/auth/handshake", json={"client_id": "pytest", "nonce": nonce, "mac": mac})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}
