"""Pluggable speech-to-text. Specs:

  openai:<model>      OpenAI /v1/audio/transcriptions (e.g. gpt-4o-mini-transcribe)
  groq:<model>        any OpenAI-compatible transcription endpoint via base_urls
  gemini:<model>      Google Gemini generateContent with inline WAV audio
  openrouter:<model>  an audio model on OpenRouter (e.g. google/gemini-3.1-flash-lite),
                      so one OpenRouter key covers planner, decider and speech
  fake:<text>         returns fixed text (tests)
"""
from __future__ import annotations

import asyncio
import base64
import io
import time
import wave
from typing import Protocol

import httpx

from ..config import Config, split_spec
from ..providers._http import _safe_error_text, client


class STT(Protocol):
    name: str

    async def transcribe(self, pcm: bytes, rate: int) -> str: ...


def pcm_to_wav(pcm: bytes, rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


class OpenAITranscription:
    def __init__(self, model: str, api_key: str | None, base_url: str, vendor: str = "openai"):
        self.model = model
        self.name = f"{vendor}:{model}"
        self._key = api_key
        self.base_url = base_url
        self.last_ms = 0.0

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        if not self._key:
            raise RuntimeError(f"no API key for STT {self.name}")
        t0 = time.perf_counter()
        resp = await client(self.base_url).post(
            f"{self.base_url}/audio/transcriptions",
            headers={"authorization": f"Bearer {self._key}"},
            data={"model": self.model, "response_format": "json"},
            files={"file": ("audio.wav", pcm_to_wav(pcm, rate), "audio/wav")},
            timeout=httpx.Timeout(30.0),
        )
        self.last_ms = (time.perf_counter() - t0) * 1000
        if resp.status_code >= 400:
            raise RuntimeError(f"STT HTTP {resp.status_code}: {resp.text[:200]}")
        return (resp.json().get("text") or "").strip()


class GeminiTranscription:
    _PROMPT = (
        "Transcribe this audio verbatim. Return only the spoken words, "
        "or an empty string if there is no speech."
    )

    def __init__(self, model: str, api_key: str | None, base_url: str):
        self.model = (model or "gemini-3.5-flash-lite").removeprefix("models/")
        self.name = f"gemini:{self.model}"
        self._key = api_key
        self.base_url = base_url
        self.last_ms = 0.0

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        if not self._key:
            raise RuntimeError(f"no API key for STT {self.name}")
        audio_b64 = base64.b64encode(pcm_to_wav(pcm, rate)).decode("ascii")
        payload = {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"inline_data": {"mime_type": "audio/wav", "data": audio_b64}},
                        {"text": self._PROMPT},
                    ],
                }
            ],
            "generationConfig": {"temperature": 0.0, "maxOutputTokens": 256},
        }
        t0 = time.perf_counter()
        resp = await client(self.base_url).post(
            f"{self.base_url}/models/{self.model}:generateContent",
            headers={"x-goog-api-key": self._key, "content-type": "application/json"},
            json=payload,
            timeout=httpx.Timeout(30.0),
        )
        self.last_ms = (time.perf_counter() - t0) * 1000
        if resp.status_code >= 400:
            raise RuntimeError(f"STT HTTP {resp.status_code}: {_safe_error_text(resp.content, 200)}")
        parts = [
            part.get("text", "")
            for cand in resp.json().get("candidates", [])
            for part in cand.get("content", {}).get("parts", [])
            if part.get("text") and not part.get("thought")
        ]
        return "".join(parts).strip()


class OpenRouterTranscription:
    """Speech to text through a chat model that hears audio.

    Hedged: when the first model fails, or has not answered within HEDGE_S,
    the next model in the list starts too, and the first transcript back
    wins. Google's audio endpoints on OpenRouter returned 502s for hours on
    15 Dec 2026, and a lost request is a lost spoken command.
    """

    _PROMPT = (
        "The audio is someone at a Mac, usually speaking short commands to a computer assistant: "
        "open an app (Open Notes, Open Safari, Open Calculator), search for something, click, type, "
        "write a note or an email, scroll, stop. Prefer those words and Mac app names when the audio "
        "allows them. Transcribe the audio verbatim, including false starts. Reply with the "
        "transcript only, or nothing if there is no speech."
    )
    FALLBACKS = ("xiaomi/mimo-v2.6-flash", "qwen/qwen3.8-omni-flash")
    HEDGE_S = 1.6

    def __init__(self, model: str, api_key: str | None, base_url: str, fallbacks: tuple[str, ...] | None = None):
        self.model = model or "google/gemini-3.1-flash-lite"
        self.name = f"openrouter:{self.model}"
        self._key = api_key
        self.base_url = base_url
        self.models = [self.model] + [m for m in (self.FALLBACKS if fallbacks is None else fallbacks) if m != self.model]
        self.last_ms = 0.0
        self.last_model = self.model

    async def _one(self, model: str, audio_b64: str) -> str:
        payload = {
            "model": model,
            "max_tokens": 300,
            "messages": [
                {"role": "system", "content": self._PROMPT},
                {"role": "user", "content": [{"type": "input_audio", "input_audio": {"data": audio_b64, "format": "wav"}}]},
            ],
        }
        mandatory = model in _STT_REASONING
        if mandatory:
            payload["reasoning"] = {"effort": "minimal", "exclude": True}
            payload["max_tokens"] = 2300
        else:
            payload["reasoning"] = {"enabled": False}
            payload["temperature"] = 0
        resp = await client(self.base_url).post(
            f"{self.base_url}/chat/completions",
            headers={"authorization": f"Bearer {self._key}", "content-type": "application/json", "x-title": "Deep Dive"},
            json=payload,
            timeout=httpx.Timeout(15.0),
        )
        if resp.status_code == 400 and not mandatory and b"reasoning is mandatory" in resp.content.lower():
            _STT_REASONING.add(model)
            return await self._one(model, audio_b64)
        if resp.status_code >= 400:
            raise RuntimeError(f"STT HTTP {resp.status_code}: {_safe_error_text(resp.content, 200)}")
        choices = resp.json().get("choices") or [{}]
        return ((choices[0].get("message") or {}).get("content") or "").strip()

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        if not self._key:
            raise RuntimeError(f"no API key for STT {self.name}")
        audio_b64 = base64.b64encode(pcm_to_wav(pcm, rate)).decode("ascii")
        t0 = time.perf_counter()
        queue = list(self.models)
        running: dict[asyncio.Task, str] = {}
        errors: list[str] = []

        def launch() -> None:
            if queue:
                m = queue.pop(0)
                running[asyncio.create_task(self._one(m, audio_b64))] = m

        launch()
        try:
            while running:
                done, _ = await asyncio.wait(running, timeout=self.HEDGE_S, return_when=asyncio.FIRST_COMPLETED)
                if not done:
                    launch()  # slow: start the next model alongside
                    continue
                for task in done:
                    model = running.pop(task)
                    exc = task.exception()
                    if exc is None:
                        self.last_ms = (time.perf_counter() - t0) * 1000
                        self.last_model = model
                        return task.result()
                    errors.append(f"{model}: {exc}")
                if not running:
                    launch()  # failed: try the next model now
        finally:
            for task in running:
                task.cancel()
        self.last_ms = (time.perf_counter() - t0) * 1000
        raise RuntimeError("; ".join(errors)[:400] or "STT failed")


# Audio models that refuse reasoning off; learned on the first refusal.
_STT_REASONING: set[str] = set()


class FakeSTT:
    def __init__(self, text: str = ""):
        self.text = text
        self.name = "fake"
        self.calls = 0

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        self.calls += 1
        # Partial transcripts grow with audio length, like a real recognizer.
        words = self.text.split()
        secs = len(pcm) / 2 / rate
        n = max(1, min(len(words), int(secs * 3)))
        return " ".join(words[:n])


# Used when the configured recognizer's vendor has no key but OpenRouter does
# (an OpenRouter-only setup would otherwise hear nothing).
OPENROUTER_STT = "openrouter:google/gemini-3.1-flash-lite"


def make_stt(spec: str, config: Config) -> STT:
    vendor, model = split_spec(spec)
    if vendor not in {"fake", "openrouter"} and not config.api_key(vendor) and config.api_key("openrouter"):
        vendor, model = split_spec(OPENROUTER_STT)
    if vendor == "fake":
        return FakeSTT(model)
    if vendor in {"openai", "groq", "openai-compatible"}:
        return OpenAITranscription(model, config.api_key(vendor), config.base_url(vendor), vendor)
    if vendor == "gemini":
        return GeminiTranscription(model, config.api_key("gemini"), config.base_url("gemini"))
    if vendor == "openrouter":
        return OpenRouterTranscription(model, config.api_key("openrouter"), config.base_url("openrouter"))
    raise ValueError(f"unknown STT {spec!r}")
