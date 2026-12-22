"""Lightweight stdlib OpenAI-compatible LLM & Embedding client for Cortex cognition tasks.

No external SDK required; silently degrades to offline fallbacks when unconfigured.
"""
from __future__ import annotations

import json
import os
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def resolve_llm_config(override: dict[str, Any] | None = None) -> dict[str, str] | None:
    cfg = dict(override or {})
    base_url = str(cfg.get("base_url") or os.getenv("ATLAS_CORTEX_LLM_URL") or "").strip().rstrip("/")
    api_key = str(cfg.get("api_key") or os.getenv("ATLAS_CORTEX_LLM_KEY") or "").strip()
    model = str(cfg.get("model") or os.getenv("ATLAS_CORTEX_LLM_MODEL") or "").strip()
    if not base_url or not model:
        return None
    return {"base_url": base_url, "api_key": api_key, "model": model}


def resolve_embed_config(override: dict[str, Any] | None = None) -> dict[str, str] | None:
    cfg = dict(override or {})
    base_url = str(cfg.get("base_url") or os.getenv("ATLAS_CORTEX_EMBED_URL") or "").strip().rstrip("/")
    api_key = str(cfg.get("api_key") or os.getenv("ATLAS_CORTEX_EMBED_KEY") or os.getenv("ATLAS_CORTEX_LLM_KEY") or "").strip()
    model = str(cfg.get("model") or os.getenv("ATLAS_CORTEX_EMBED_MODEL") or "").strip()
    if not base_url or not model:
        return None
    return {"base_url": base_url, "api_key": api_key, "model": model}


def chat_completion(
    system_prompt: str,
    user_prompt: str,
    *,
    llm_config: dict[str, Any] | None = None,
    temperature: float = 0.3,
    max_tokens: int = 3200,
    timeout: float = 45.0,
) -> str | None:
    cfg = resolve_llm_config(llm_config)
    if not cfg:
        return None
    url = cfg["base_url"]
    if not url.endswith("/chat/completions"):
        url = url + "/chat/completions"
    payload = {
        "model": cfg["model"],
        "temperature": temperature,
        "max_tokens": max_tokens,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if cfg["api_key"]:
        headers["Authorization"] = f"Bearer {cfg['api_key']}"
    req = Request(url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers=headers, method="POST")
    try:
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read(4 * 1024 * 1024)
        data = json.loads(raw.decode("utf-8", errors="replace"))
        choices = data.get("choices") or []
        if not choices:
            return None
        msg = choices[0].get("message") or {}
        content = msg.get("content")
        return content.strip() if isinstance(content, str) and content.strip() else None
    except (HTTPError, URLError, OSError, ValueError, KeyError):
        return None


def fetch_embedding(
    text: str,
    *,
    embed_config: dict[str, Any] | None = None,
    timeout: float = 10.0,
) -> list[float] | None:
    cfg = resolve_embed_config(embed_config)
    if not cfg or not text.strip():
        return None
    url = cfg["base_url"]
    if not url.endswith("/embeddings"):
        url = url + "/embeddings"
    payload = {"model": cfg["model"], "input": text[:4000]}
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if cfg["api_key"]:
        headers["Authorization"] = f"Bearer {cfg['api_key']}"
    req = Request(url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers=headers, method="POST")
    try:
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read(2 * 1024 * 1024)
        data = json.loads(raw.decode("utf-8", errors="replace"))
        rows = data.get("data") or []
        if not rows or not isinstance(rows[0].get("embedding"), list):
            return None
        vec = [float(x) for x in rows[0]["embedding"]]
        return vec if vec else None
    except (HTTPError, URLError, OSError, ValueError, KeyError, TypeError):
        return None
