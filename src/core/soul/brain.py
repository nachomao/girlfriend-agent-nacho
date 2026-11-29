"""Dual-mode brain provider for girlfriend-agent's soul layer.

Mode A (default, zero extra API key):
  Returns None from generate() so Grok Bot itself acts as the reasoning brain via
  Routine prepare/commit skills, and standalone runs fall back cleanly to deterministic rules.

Mode B (optional OpenAI/xAI-compatible API key):
  Calls configured provider (xAI Grok, OpenAI, OpenRouter, Groq, Together, Ollama, Venice)
  under a SQLite-persisted hard daily call cap so autonomous loops can never cause bill shock.
"""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Any

import httpx

from src.core.soul.types import BrainConfig, DEFAULT_DAILY_LLM_CAP

logger = logging.getLogger(__name__)

PROVIDER_PRESETS: dict[str, tuple[str, str]] = {
    "xai": ("https://api.x.ai/v1", "grok-3-mini"),
    "grok": ("https://api.x.ai/v1", "grok-3-mini"),
    "openai": ("https://api.openai.com/v1", "gpt-4o-mini"),
    "openrouter": ("https://openrouter.ai/api/v1", "meta-llama/llama-3.3-70b-instruct:free"),
    "groq": ("https://api.groq.com/openai/v1", "llama-3.3-70b-versatile"),
    "together": ("https://api.together.xyz/v1", "meta-llama/Llama-3.3-70B-Instruct-Turbo"),
    "ollama": ("http://localhost:11434/v1", "qwen2.5:7b"),
    "venice": ("https://api.venice.ai/api/v1", "zai-org-glm-4.7"),
}


def resolve_brain_config_from_env() -> BrainConfig:
    """Resolve optional LLM brain config from environment variables.

    Supported env vars:
      SOUL_LLM_PROVIDER   - optional preset name (xai, openai, openrouter, groq, ollama, ...)
      SOUL_LLM_BASE_URL   - explicit OpenAI-compatible base URL
      SOUL_LLM_API_KEY    - API key (or XAI_API_KEY / OPENAI_API_KEY fallback if SOUL_LLM_USE_HOST_KEY=true)
      SOUL_LLM_MODEL      - model identifier
      SOUL_DAILY_CAP      - hard daily call cap persisted in SQLite (default 200)
    """
    preset_name = os.environ.get("SOUL_LLM_PROVIDER", "").strip().lower()
    preset_url, preset_model = PROVIDER_PRESETS.get(preset_name, ("", ""))

    api_key = os.environ.get("SOUL_LLM_API_KEY", "").strip()
    if not api_key and os.environ.get("SOUL_LLM_USE_HOST_KEY", "").lower() in ("1", "true", "yes"):
        api_key = os.environ.get("XAI_API_KEY", "").strip() or os.environ.get("OPENAI_API_KEY", "").strip()

    base_url = os.environ.get("SOUL_LLM_BASE_URL", "").strip() or preset_url
    model = os.environ.get("SOUL_LLM_MODEL", "").strip() or preset_model

    if not base_url and api_key:
        # Sensible default for xAI Grok users if key starts with xai-
        if api_key.startswith("xai-"):
            base_url, default_m = PROVIDER_PRESETS["xai"]
            model = model or default_m
        else:
            base_url, default_m = PROVIDER_PRESETS["openai"]
            model = model or default_m

    try:
        daily_cap = int(os.environ.get("SOUL_DAILY_CAP", str(DEFAULT_DAILY_LLM_CAP)))
    except ValueError:
        daily_cap = DEFAULT_DAILY_LLM_CAP

    return BrainConfig(
        provider_url=base_url.rstrip("/"),
        api_key=api_key,
        model=model,
        daily_cap=max(0, daily_cap),
    )


def extract_json(raw: str) -> dict[str, Any] | None:
    """Robustly parse a JSON object from LLM text (handles fenced code blocks & prose wrappers)."""
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()

    # Try fenced ```json ... ``` first
    fence = re.search(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", text, re.IGNORECASE)
    if fence:
        try:
            obj = json.loads(fence.group(1))
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass

    # Try direct parse
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass

    # Balanced-brace scan for first valid JSON object
    start = text.find("{")
    while start != -1:
        depth = 0
        in_str = False
        escaped = False
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    candidate = text[start : i + 1]
                    try:
                        obj = json.loads(candidate)
                        if isinstance(obj, dict):
                            return obj
                    except Exception:
                        break
        start = text.find("{", start + 1)

    return None


class SoulBrain:
    """Optional OpenAI/xAI-compatible LLM brain with SQLite-persisted daily call cap."""

    def __init__(self, store, config: BrainConfig | None = None):
        self.store = store
        self._explicit_config = config

    @property
    def config(self) -> BrainConfig:
        if self._explicit_config is not None:
            return self._explicit_config
        return resolve_brain_config_from_env()

    def is_configured(self) -> bool:
        cfg = self.config
        if not cfg.provider_url or not cfg.model:
            return False
        # Local Ollama does not require an API key
        if "localhost" in cfg.provider_url or "127.0.0.1" in cfg.provider_url:
            return True
        return bool(cfg.api_key)

    def get_cap_status(self) -> dict[str, Any]:
        cfg = self.config
        usage = self.store.get_api_cap_usage(cfg.api_key or cfg.provider_url or "default")
        return {
            "configured": self.is_configured(),
            "provider": self._identify_provider(cfg.provider_url),
            "model": cfg.model,
            "used_today": usage["count"],
            "daily_cap": cfg.daily_cap,
            "date": usage["date"],
            "remaining": max(0, cfg.daily_cap - usage["count"]),
        }

    def generate(
        self,
        system_prompt: str,
        user_message: str,
        *,
        temperature: float = 0.5,
        max_tokens: int = 1024,
    ) -> dict[str, str] | None:
        """Call configured OpenAI-compatible provider if configured and under SQLite daily cap.

        Returns {"text": ..., "provider": ..., "model": ...} or None if unconfigured/capped/failed.
        """
        cfg = self.config
        if not self.is_configured():
            return None

        key_id = cfg.api_key or cfg.provider_url or "default"
        if not self.store.check_and_increment_api_cap(key_id, cfg.daily_cap):
            logger.warning("SoulBrain daily cap reached (%d). Falling back to deterministic/host mode.", cfg.daily_cap)
            return None

        url = f"{cfg.provider_url}/chat/completions"
        provider_name = self._identify_provider(cfg.provider_url)
        headers = {"Content-Type": "application/json"}
        if cfg.api_key:
            headers["Authorization"] = f"Bearer {cfg.api_key}"

        payload: dict[str, Any] = {
            "model": cfg.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_message},
            ],
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": False,
        }

        try:
            with httpx.Client(timeout=cfg.timeout_s) as client:
                resp = client.post(url, headers=headers, json=payload)
            if resp.status_code != 200:
                logger.warning("SoulBrain %s HTTP %d: %s", provider_name, resp.status_code, resp.text[:200])
                return None
            data = resp.json()
            text = (
                data.get("choices", [{}])[0]
                .get("message", {})
                .get("content", "")
            )
            if not isinstance(text, str) or not text.strip():
                return None
            return {"text": text.strip(), "provider": provider_name, "model": cfg.model}
        except Exception as exc:
            logger.warning("SoulBrain %s call failed: %s", provider_name, exc)
            return None

    @staticmethod
    def _identify_provider(base_url: str) -> str:
        low = (base_url or "").lower()
        if "api.x.ai" in low:
            return "xai"
        if "openai.com" in low:
            return "openai"
        if "openrouter.ai" in low:
            return "openrouter"
        if "groq.com" in low:
            return "groq"
        if "together.xyz" in low:
            return "together"
        if "venice.ai" in low:
            return "venice"
        if "localhost" in low or "127.0.0.1" in low:
            return "ollama"
        return "custom" if low else "host-driven"
