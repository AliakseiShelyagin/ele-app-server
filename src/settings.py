"""Configuration: non-secret values from config.json, secrets from environment / .env.

config.json holds every tunable value and is editable at runtime by the super user
(see app/admin). Secrets never go to config.json; they are read from the process
environment, falling back to the .env file referenced by paths.env_file (server/.env, template env.example).
"""
from __future__ import annotations

import copy
import json
import os
import threading
from pathlib import Path
from typing import Any

SERVER_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = Path(os.environ.get("ELE_CONFIG", SERVER_DIR / "config.json"))

# Names of secrets the server understands. Values are never written to config.json or logs.
SECRET_KEYS = (
    "ELE_CLIENT_KEY",          # shared key the client app uses for the handshake
    "ELE_SUPERUSER_PASSWORD_HASH",  # sha256 hex of the super user password
    "ELE_SUPERUSER_PASSWORD",  # deprecated plain-text fallback
    "OPENROUTER_TOKEN",        # agent system
    "MOUSER_API_KEY",          # optional indexer source
    "DIGIKEY_CLIENT_ID",       # optional indexer source
    "DIGIKEY_CLIENT_SECRET",
)


class Settings:
    """Thread-safe holder for config.json plus secrets."""

    def __init__(self, path: Path = CONFIG_PATH):
        self._path = path
        self._lock = threading.RLock()
        self._data: dict[str, Any] = {}
        self._secrets: dict[str, str] = {}
        self.reload()

    # ---- config.json -------------------------------------------------------------
    def reload(self) -> None:
        with self._lock:
            self._data = json.loads(self._path.read_text(encoding="utf-8"))
            self._secrets = self._load_secrets()

    def get(self, dotted: str, default: Any = None) -> Any:
        with self._lock:
            node: Any = self._data
            for part in dotted.split("."):
                if not isinstance(node, dict) or part not in node:
                    return default
                node = node[part]
            return copy.deepcopy(node)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._data)

    def replace(self, new_data: dict[str, Any]) -> None:
        """Validate and persist a whole new config (super user edit)."""
        if not isinstance(new_data, dict):
            raise ValueError("config must be a JSON object")
        missing = [k for k in self._data if k not in new_data]
        if missing:
            raise ValueError(f"config is missing top-level sections: {missing}")
        text = json.dumps(new_data, indent=2, ensure_ascii=False)
        for secret in self._secrets.values():
            if secret and secret in text:
                raise ValueError("config.json must not contain secrets")
        with self._lock:
            tmp = self._path.with_suffix(".json.tmp")
            tmp.write_text(text + "\n", encoding="utf-8")
            tmp.replace(self._path)
            self._data = new_data

    # ---- paths -------------------------------------------------------------------
    def path(self, key: str) -> Path:
        p = Path(self.get(f"paths.{key}"))
        return p if p.is_absolute() else (SERVER_DIR / p).resolve()

    # ---- secrets -----------------------------------------------------------------
    def _load_secrets(self) -> dict[str, str]:
        values: dict[str, str] = {}
        env_file = self._data.get("paths", {}).get("env_file")
        if env_file:
            p = Path(env_file)
            p = p if p.is_absolute() else (SERVER_DIR / p).resolve()
            if p.is_file():
                for line in p.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    values[k.strip()] = v.strip().strip('"').strip("'")
        for k in SECRET_KEYS:  # real environment wins over .env
            if os.environ.get(k):
                values[k] = os.environ[k]
        return values

    def secret(self, key: str) -> str:
        with self._lock:
            return self._secrets.get(key, "")


settings = Settings()
