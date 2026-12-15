"""OpenRouter: one key, most models. Any model id OpenRouter lists works,
e.g. openrouter:google/gemini-3.1-flash-lite or openrouter:qwen/qwen2.5-vl-72b-instruct."""
from __future__ import annotations

import re
import time
from typing import AsyncIterator, Sequence

import httpx

from .base import Frame, Message, ProviderError, ToolSpec
from .openai_compatible import OpenAICompatibleProvider

# Models that refuse a request with reasoning switched off (OpenRouter answers
# 400 "Reasoning is mandatory for this endpoint and cannot be disabled"), e.g.
# openai/gpt-6.3-astra or google/gemini-3.5-flash-lite. Learned on the first
# refusal and kept for the process, so only the first request pays for it.
_REASONING_REQUIRED: set[str] = set()
MANDATORY = "reasoning is mandatory"
# Room for the reasoning tokens on top of the answer, so a reasoning model
# does not spend the whole budget thinking and return no lines.
REASONING_HEADROOM = 2000
# When a model's upstream is down or rate limited (OpenRouter 429/5xx: Google's
# endpoints did this for whole hours on 15 Dec 2026), the request goes once to
# a model from another vendor that also reads screenshots. Only before any
# text came back, so an answer is never stitched from two models.
FALLBACK = "anthropic/claude-haiku-5.5"
_UPSTREAM_DOWN = re.compile(r"HTTP (429|5\d\d)\b|provider returned error|operation was aborted", re.I)


# model -> monotonic time until which requests skip it and go to the fallback
# (a down upstream fails every request; each failure costs about a second).
_DOWN_UNTIL: dict[str, float] = {}
DOWN_FOR_S = 60.0


def upstream_down(exc: BaseException) -> bool:
    return isinstance(exc, httpx.TimeoutException) or (
        isinstance(exc, ProviderError) and bool(_UPSTREAM_DOWN.search(str(exc)))
    )


class OpenRouterProvider(OpenAICompatibleProvider):
    vendor = "openrouter"
    fallback: str | None = FALLBACK
    fell_back: str | None = None  # the model that answered the last request instead

    def headers(self) -> dict[str, str]:
        if not self._key:
            raise ProviderError("no OpenRouter API key (set OPENROUTER_API_KEY)")
        h = super().headers()
        h["x-title"] = "Deep Dive"
        return h

    @property
    def reasoning_required(self) -> bool:
        return self.model in _REASONING_REQUIRED

    def payload(self, messages: list[Message], images: Sequence[Frame], max_tokens: int) -> dict:
        p = super().payload(messages, images, max_tokens)
        if self.reasoning_required:
            # The least thinking the model allows; such models also reject a
            # temperature.
            p["reasoning"] = {"effort": "low", "exclude": True}
            p.pop("temperature", None)
            p["max_tokens"] = max_tokens + REASONING_HEADROOM
        else:
            # Keep latency low: no reasoning tokens unless the model requires them.
            p["reasoning"] = {"enabled": False}
        p["usage"] = {"include": True}
        return p

    async def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        if self.fallback and _DOWN_UNTIL.get(self.model, 0) > time.monotonic():
            other = OpenRouterProvider(self.fallback, self._key, self.base_url)
            other.fallback = None
            self.fell_back = self.fallback
            async for chunk in other.stream(messages, images=images, tools=tools, max_tokens=max_tokens):
                yield chunk
            self.timing = other.timing
            return
        yielded = False
        try:
            try:
                async for chunk in super().stream(messages, images=images, tools=tools, max_tokens=max_tokens):
                    yielded = True
                    yield chunk
            except ProviderError as exc:
                if MANDATORY not in str(exc).lower() or self.reasoning_required:
                    raise
                _REASONING_REQUIRED.add(self.model)
                async for chunk in super().stream(messages, images=images, tools=tools, max_tokens=max_tokens):
                    yielded = True
                    yield chunk
        except (ProviderError, httpx.TimeoutException) as exc:
            if yielded or not self.fallback or self.fallback == self.model or not upstream_down(exc):
                raise
            _DOWN_UNTIL[self.model] = time.monotonic() + DOWN_FOR_S
            other = OpenRouterProvider(self.fallback, self._key, self.base_url)
            other.fallback = None
            self.fell_back = self.fallback
            async for chunk in other.stream(messages, images=images, tools=tools, max_tokens=max_tokens):
                yield chunk
            self.timing = other.timing


async def list_models(base_url: str = "https://openrouter.ai/api/v1") -> list[dict]:
    """Public model list (no key needed)."""
    from ._http import client

    resp = await client(base_url).get(f"{base_url}/models")
    resp.raise_for_status()
    return resp.json().get("data", [])


def create(model: str, config) -> OpenRouterProvider:
    return OpenRouterProvider(model, config.api_key("openrouter"), config.base_url("openrouter"))
