from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence

import httpx

logger = logging.getLogger("rabok.llm")

_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.IGNORECASE | re.DOTALL)
_LEADING_TAG_RE = re.compile(
    r"^\s*\[\s*(?:crow|operator|assistant|system|user|bot|ai)\s*\]\s*[:\-]?\s*",
    re.IGNORECASE,
)
_ROLEPLAY_SPLIT_RE = re.compile(r"\[\s*(?:toilet|operator|user|narrator)\s*\]", re.IGNORECASE)
_COT_LEAK_RE = re.compile(
    r"(?:determine the persona|analyze (?:the )?user(?:'s)? (?:input|request)|"
    r"draft\s*1\s*:|brainstorming options|we need to respond as)",
    re.IGNORECASE,
)
_SECRET_LEAK_RE = re.compile(
    r"(?:sk-[A-Za-z0-9_-]{16,}|\b\d{7,12}:[A-Za-z0-9_-]{25,}\b)",
    re.IGNORECASE,
)
_CYRILLIC_RE = re.compile(r"[а-яА-ЯёЁ]")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


@dataclass(frozen=True)
class GenerationResult:
    text: str
    model_used: str


class LLMGenerationError(RuntimeError):
    """Raised when all models in the cascade fail or return unusable output."""


def sanitize_reply(raw_text: str, require_cyrillic: bool = False) -> Optional[str]:
    """Clean model output and reject CoT leaks, roleplay splits, or secret patterns."""
    if not raw_text:
        return None

    cleaned = _THINK_BLOCK_RE.sub("", raw_text).strip()
    if not cleaned:
        return None

    # Reject obvious chain-of-thought leaks or multi-character hallucination splits
    if _COT_LEAK_RE.search(cleaned):
        return None
    if _ROLEPLAY_SPLIT_RE.search(cleaned):
        return None

    # Strip leading [Crow] / [ Crow ] tags line-by-line
    lines = []
    for line in cleaned.splitlines():
        stripped_line = _LEADING_TAG_RE.sub("", line).strip()
        if stripped_line:
            lines.append(stripped_line)
    cleaned = "\n".join(lines).strip()
    if not cleaned:
        return None

    # Reject if any secret token pattern appears
    if _SECRET_LEAK_RE.search(cleaned):
        return None

    # Reject pure-English hallucinations or accidental CJK characters when replying in Russian
    if require_cyrillic and (not _CYRILLIC_RE.search(cleaned) or _CJK_RE.search(cleaned)):
        return None

    # Keep Telegram replies punchy (guard against runaway generation)
    if len(cleaned) > 1500:
        cutoff = cleaned[:1500]
        last_punct = max(cutoff.rfind("."), cutoff.rfind("!"), cutoff.rfind("?"))
        if last_punct > 400:
            cleaned = cutoff[: last_punct + 1].strip()
        else:
            cleaned = cutoff.rstrip() + "..."

    return cleaned


class CrowLLMClient:
    """Async OpenAI-compatible CrowLLM client with isolated keys and automatic model fallback."""

    def __init__(
        self,
        base_url: str,
        timeout_seconds: float = 24.0,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_seconds, connect=8.0)
        )

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def generate_reply(
        self,
        *,
        api_key: str,
        models: Sequence[str],
        system_prompt: str,
        history: Sequence[Dict[str, str]],
        temperature: float = 0.85,
        expect_cyrillic: bool = True,
    ) -> GenerationResult:
        if not models:
            raise LLMGenerationError("No models configured")

        messages: List[Dict[str, str]] = [{"role": "system", "content": system_prompt}]
        for item in history:
            role = item.get("role")
            content = item.get("content")
            if role in ("user", "assistant") and isinstance(content, str) and content.strip():
                cleaned_item = content.strip()
                if len(messages) > 1 and messages[-1]["role"] == role:
                    messages[-1]["content"] += "\n" + cleaned_item
                else:
                    messages.append({"role": role, "content": cleaned_item})

        endpoint = f"{self.base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

        last_reason = "unknown"
        for model in models:
            payload = {
                "model": model,
                "messages": messages,
                "temperature": temperature,
                "max_tokens": 1024,
            }
            try:
                resp = await self._client.post(endpoint, headers=headers, json=payload)
            except (httpx.TimeoutException, httpx.RequestError) as exc:
                last_reason = f"{model}: network/timeout ({type(exc).__name__})"
                logger.warning("CrowLLM request failed on %s", last_reason)
                continue

            if resp.status_code != 200:
                last_reason = f"{model}: HTTP {resp.status_code}"
                logger.warning("CrowLLM non-200 response: %s", last_reason)
                continue

            try:
                data = resp.json()
            except ValueError:
                last_reason = f"{model}: invalid JSON"
                logger.warning("CrowLLM invalid JSON from %s", model)
                continue

            if "error" in data:
                err_type = data.get("error", {}).get("type", "api_error")
                last_reason = f"{model}: {err_type}"
                logger.warning("CrowLLM API error: %s", last_reason)
                continue

            choices = data.get("choices") or []
            if not choices:
                last_reason = f"{model}: empty choices"
                continue

            raw_content = (choices[0].get("message") or {}).get("content") or ""
            sanitized = sanitize_reply(raw_content, require_cyrillic=expect_cyrillic)
            if not sanitized:
                last_reason = f"{model}: output rejected by sanitizer"
                logger.warning("CrowLLM output rejected for %s", model)
                continue

            return GenerationResult(text=sanitized, model_used=model)

        raise LLMGenerationError(f"All models failed ({last_reason})")
