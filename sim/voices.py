"""Spoken requests for the scenarios: OpenAI text to speech, 24 kHz mono
WAV, with real pauses where a person would hesitate."""
from __future__ import annotations

import hashlib
import io
import os
import sys
import wave
from pathlib import Path

import httpx

OUT = Path(__file__).parent / "voices"
VOICE = os.environ.get("SIM_VOICE", "ash")


def tts(text: str) -> bytes:
    r = httpx.post("https://api.openai.com/v1/audio/speech", timeout=60,
                   headers={"authorization": f"Bearer {os.environ['OPENAI_API_KEY']}"},
                   json={"model": "gpt-4o-mini-tts", "voice": VOICE, "input": text, "response_format": "pcm",
                         "instructions": "Casual, natural, a person talking to their computer."})
    r.raise_for_status()
    return r.content  # PCM16 24 kHz mono


def build(parts: list) -> Path:
    """parts: strings to say and floats (seconds of silence)."""
    key = hashlib.sha1(repr((VOICE, parts)).encode()).hexdigest()[:12]
    path = OUT / f"{key}.wav"
    if path.exists():
        return path
    OUT.mkdir(exist_ok=True)
    pcm = b""
    for p in parts:
        pcm += b"\0\0" * int(24000 * p) if isinstance(p, (int, float)) else tts(p)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(24000)
        w.writeframes(pcm)
    return path


if __name__ == "__main__":
    print(build([" ".join(sys.argv[1:]) or "Open Notes."]))
