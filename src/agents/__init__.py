"""Universal agent system (OpenRouter).

This module knows nothing about components or documents. A caller picks a *profile*
(model + limits, defined in config.json -> agents.profiles), passes a system prompt and
user content, and gets text or parsed JSON back. Use it only where the plan explicitly
asks for an agent.

    from src.agents import Agent, AgentUnavailable
    result = Agent("component_classifier").json(system_prompt, user_text)
"""
from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

import httpx

from ..settings import settings

log = logging.getLogger("agents")


class AgentUnavailable(RuntimeError):
    """Agents are disabled in config or no OPENROUTER_TOKEN is set."""


class AgentError(RuntimeError):
    """The model call failed or returned unusable output."""


def available() -> bool:
    return bool(settings.get("agents.enabled", False) and settings.secret("OPENROUTER_TOKEN"))


class Agent:
    def __init__(self, profile: str):
        self.profile_name = profile
        self.profile = settings.get(f"agents.profiles.{profile}")
        if not self.profile:
            raise ValueError(f"unknown agent profile {profile}")

    def chat(self, messages: list[dict[str, str]], *, json_mode: bool = False) -> str:
        if not available():
            raise AgentUnavailable("agents disabled or OPENROUTER_TOKEN missing")
        body: dict[str, Any] = {
            "model": self.profile["model"],
            "messages": messages,
            "temperature": self.profile.get("temperature", settings.get("agents.temperature", 0)),
            "max_tokens": self.profile.get("max_tokens", 800),
        }
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        # profile-specific request options, e.g. OpenRouter's web search plugin
        body.update(self.profile.get("extra", {}))
        headers = {
            "Authorization": f"Bearer {settings.secret('OPENROUTER_TOKEN')}",
            "Content-Type": "application/json",
            "X-Title": settings.get("agents.app_title", "ele-toolkit"),
        }
        # a profile may override the global timeout / retries (fast profiles for interactive use)
        retries = self.profile.get("max_retries", settings.get("agents.max_retries", 2))
        timeout = self.profile.get("timeout_s", settings.get("agents.timeout_s", 60))
        last: Exception | None = None
        for attempt in range(retries + 1):
            try:
                r = httpx.post(settings.get("agents.base_url"), json=body, headers=headers,
                               timeout=timeout)
                if r.status_code == 429 or r.status_code >= 500:
                    raise AgentError(f"HTTP {r.status_code}")
                r.raise_for_status()
                data = r.json()
                text = data["choices"][0]["message"]["content"] or ""
                usage = data.get("usage", {})
                log.info("agent %s (%s): %s tokens", self.profile_name, self.profile["model"], usage.get("total_tokens"))
                return text
            except (httpx.HTTPError, AgentError, KeyError, ValueError) as exc:
                last = exc
                if attempt < retries:
                    time.sleep(1.5 * (attempt + 1))
        raise AgentError(f"agent {self.profile_name} failed: {last}")

    def text(self, system: str, user: str) -> str:
        return self.chat([{"role": "system", "content": system}, {"role": "user", "content": user}])

    def json(self, system: str, user: str) -> Any:
        raw = self.chat([{"role": "system", "content": system}, {"role": "user", "content": user}], json_mode=True)
        return parse_json(raw)


def parse_json(raw: str) -> Any:
    text = raw.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    try:
        return json.loads(text)
    except ValueError:
        m = re.search(r"(\{.*\}|\[.*\])", text, re.S)
        if m:
            try:
                return json.loads(m.group(1))
            except ValueError:
                pass
    raise AgentError(f"model did not return JSON: {raw[:200]}")
