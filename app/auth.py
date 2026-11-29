"""Client handshake, sessions and super-user elevation.

Handshake (challenge-response, the key never travels over the wire):
  1. GET  /api/auth/challenge                  -> {"nonce"}
  2. POST /api/auth/handshake {client_id, nonce, mac}
         mac = hex(HMAC-SHA256(ELE_CLIENT_KEY, nonce + ":" + client_id))
                                               -> {"token", "expires_in"}
  3. Every other request: "Authorization: Bearer <token>".
Transport encryption comes from the HTTPS endpoint (tailscale funnel / serve / proxy).

Super user: the server stores only ELE_SUPERUSER_PASSWORD_HASH = hex(sha256(password)).
The client hashes the password itself and proves knowledge of the hash for a fresh nonce,
so neither the password nor the hash is ever sent:
  1. GET  /api/auth/challenge                         -> {"nonce"}
  2. POST /api/auth/superuser {nonce, proof}
         proof = hex(HMAC-SHA256(key = sha256_hex(password), nonce + ":" + client_id))
Elevation lasts auth.superuser_ttl_s (1 h) and drops if the client stops pinging
(/api/auth/ping) for auth.superuser_idle_timeout_s - that is our "client disconnected".
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import threading
import time
from dataclasses import dataclass, field

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from .settings import settings

log = logging.getLogger("auth")


@dataclass
class Session:
    token: str
    client_id: str
    created: float
    expires: float
    last_seen: float
    superuser_until: float = 0.0
    meta: dict = field(default_factory=dict)

    def is_superuser(self, now: float) -> bool:
        idle = settings.get("auth.superuser_idle_timeout_s", 120)
        return self.superuser_until > now and (now - self.last_seen) <= idle


class SessionStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._nonces: dict[str, float] = {}
        self._sessions: dict[str, Session] = {}
        self._su_failures: dict[str, list[float]] = {}

    def new_nonce(self) -> str:
        nonce = secrets.token_urlsafe(24)
        with self._lock:
            self._gc()
            self._nonces[nonce] = time.time() + settings.get("auth.challenge_ttl_s", 60)
        return nonce

    def consume_nonce(self, nonce: str) -> bool:
        with self._lock:
            exp = self._nonces.pop(nonce, None)
        return exp is not None and exp > time.time()

    def create(self, client_id: str) -> Session:
        now = time.time()
        s = Session(
            token=secrets.token_urlsafe(32),
            client_id=client_id,
            created=now,
            expires=now + settings.get("auth.session_ttl_s", 86400),
            last_seen=now,
        )
        with self._lock:
            self._gc()
            self._sessions[s.token] = s
        return s

    def get(self, token: str) -> Session | None:
        now = time.time()
        with self._lock:
            s = self._sessions.get(token)
            if s is None or s.expires < now:
                self._sessions.pop(token, None)
                return None
            # An idle gap longer than the super-user timeout ends elevation for good.
            if s.superuser_until and (now - s.last_seen) > settings.get("auth.superuser_idle_timeout_s", 120):
                s.superuser_until = 0.0
            s.last_seen = now
            return s

    def revoke(self, token: str) -> None:
        with self._lock:
            self._sessions.pop(token, None)

    def active_clients(self) -> int:
        now = time.time()
        idle = settings.get("auth.superuser_idle_timeout_s", 120) * 5
        with self._lock:
            return len({s.client_id for s in self._sessions.values() if now - s.last_seen < idle})

    def su_locked(self, client_id: str) -> bool:
        now = time.time()
        window = settings.get("auth.superuser_lockout_s", 300)
        with self._lock:
            fails = [t for t in self._su_failures.get(client_id, []) if now - t < window]
            self._su_failures[client_id] = fails
            return len(fails) >= settings.get("auth.max_failed_superuser_attempts", 5)

    def su_failed(self, client_id: str) -> None:
        with self._lock:
            self._su_failures.setdefault(client_id, []).append(time.time())

    def _gc(self) -> None:
        now = time.time()
        self._nonces = {n: e for n, e in self._nonces.items() if e > now}
        self._sessions = {t: s for t, s in self._sessions.items() if s.expires > now}


store = SessionStore()


def compute_mac(key: str, nonce: str, client_id: str) -> str:
    return hmac.new(key.encode(), f"{nonce}:{client_id}".encode(), hashlib.sha256).hexdigest()


# ---- dependencies ----------------------------------------------------------------
def _bearer(request: Request) -> str:
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    # <img> tags / downloads cannot set headers: allow ?token= for GET file endpoints.
    return request.query_params.get("token", "")


def require_session(request: Request) -> Session:
    s = store.get(_bearer(request))
    if s is None:
        raise HTTPException(401, "handshake required")
    return s


def require_superuser(session: Session = Depends(require_session)) -> Session:
    if not session.is_superuser(time.time()):
        raise HTTPException(403, "super user mode required")
    return session


# ---- routes ----------------------------------------------------------------------
router = APIRouter(prefix="/api/auth", tags=["auth"])


class HandshakeIn(BaseModel):
    client_id: str
    nonce: str
    mac: str


class SuperuserIn(BaseModel):
    nonce: str
    proof: str


_legacy_warned = False


def superuser_hash() -> str:
    """Stored sha256 hex of the super-user password ('' = not configured)."""
    global _legacy_warned
    h = settings.secret("ELE_SUPERUSER_PASSWORD_HASH").strip().lower()
    if h:
        return h
    legacy = settings.secret("ELE_SUPERUSER_PASSWORD")
    if legacy:  # old plain-text variable: still accepted, but should be replaced by the hash
        if not _legacy_warned:
            log.warning("ELE_SUPERUSER_PASSWORD is deprecated - store ELE_SUPERUSER_PASSWORD_HASH (sha256 hex) instead")
            _legacy_warned = True
        return hashlib.sha256(legacy.encode()).hexdigest()
    return ""


@router.get("/challenge")
def challenge() -> dict:
    return {"nonce": store.new_nonce()}


@router.post("/handshake")
def handshake(body: HandshakeIn) -> dict:
    key = settings.secret("ELE_CLIENT_KEY")
    if not key:
        log.error("ELE_CLIENT_KEY is not set - handshakes are impossible")
        raise HTTPException(503, "server has no client key configured")
    if not body.client_id or len(body.client_id) > settings.get("auth.client_id_max_len", 64):
        raise HTTPException(400, "bad client id")
    if not store.consume_nonce(body.nonce):
        raise HTTPException(401, "unknown or expired nonce")
    if not hmac.compare_digest(compute_mac(key, body.nonce, body.client_id), body.mac.lower()):
        log.warning("handshake failed for client %s", body.client_id)
        raise HTTPException(401, "handshake failed")
    s = store.create(body.client_id)
    log.info("client %s connected", body.client_id)
    return {"token": s.token, "expires_in": int(s.expires - s.created)}


@router.post("/ping")
def ping(session: Session = Depends(require_session)) -> dict:
    now = time.time()
    return {
        "ok": True,
        "superuser": session.is_superuser(now),
        "superuser_expires_in": max(0, int(session.superuser_until - now)) if session.is_superuser(now) else 0,
    }


@router.post("/superuser")
def superuser_login(body: SuperuserIn, session: Session = Depends(require_session)) -> dict:
    pw_hash = superuser_hash()
    if not pw_hash:
        raise HTTPException(503, "super user password is not configured on the server")
    if store.su_locked(session.client_id):
        raise HTTPException(429, "too many failed attempts, try later")
    if not store.consume_nonce(body.nonce):
        raise HTTPException(401, "unknown or expired nonce")
    if not hmac.compare_digest(compute_mac(pw_hash, body.nonce, session.client_id), body.proof.lower()):
        store.su_failed(session.client_id)
        log.warning("failed super user login from %s", session.client_id)
        raise HTTPException(401, "wrong password")
    ttl = settings.get("auth.superuser_ttl_s", 3600)
    session.superuser_until = time.time() + ttl
    log.info("client %s entered super user mode", session.client_id)
    return {"superuser": True, "expires_in": ttl}


@router.post("/superuser/logout")
def superuser_logout(session: Session = Depends(require_session)) -> dict:
    session.superuser_until = 0.0
    return {"superuser": False}


@router.post("/logout")
def logout(request: Request, session: Session = Depends(require_session)) -> dict:
    store.revoke(session.token)
    return {"ok": True}
