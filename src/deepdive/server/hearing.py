"""Hands-free listening for app sessions.

The app streams microphone audio (media kind 2). With push to talk it ends
each request with `input.audio.end`; in a hands-free session the mic stays
open and nothing marks the end, so the brain finds it:

- Voice activity: speech opens an utterance, `hangover_ms` of silence closes it.
- Partial transcripts every `partial_every_s` while you talk. Each is shown
  to you (live.transcript) and two things can start before you finish:
  "open X" opens at once (acting on the first step while you are still
  talking), and a partial the decider judges a complete request starts the
  planner speculatively: it thinks, but nothing runs until the final
  transcript says that was the whole request.
- End of speech: one decider call asks whether the speech is for the
  computer at all (side talk is ignored) and whether the request is
  complete. "Okay, can you..." waits up to `incomplete_wait_s` for the rest
  and is joined with it. `input.audio.end` (you let go of the keys) needs no
  decider: holding the keys means you were talking to it and are done.
"""
from __future__ import annotations

import asyncio
import re
import sys
import time

from ..audio.stt import make_stt
from ..audio.vad import EnergyVAD, rms_dbfs
from ..audio.voice import INTENT_COMPLETE
from ..decide import base as dq
from ..decide import get_decider

RATE = 24000
# Speech that trails off mid-request: wait for the rest before acting.
INCOMPLETE_TAIL = re.compile(
    r"(\b(can|could|would|will) you|\bplease|\b(and|or|but|then|to|the|a|an|of|for|with|in|on|um+|uh+|er+|so|like)"
    r"|,|\.\.\.|…|-)\s*$",
    re.I,
)
FILLER = re.compile(r"^(?:\s*\b(?:okay|ok|so|um+|uh+|er+|hey|right|well|alright|hmm+)\b[\s,.!?]*)+", re.I)


ACKNOWLEDGEMENT = re.compile(
    r"^(?:(?:ok|okay|alright|done|thanks|thank you|cheers|cool|great|nice|perfect|good|"
    r"awesome|got it|that's it|all done|that's done)\s*)+$",
    re.I,
)


# Short commands from a live mic come back misheard: "Open Notes" was
# transcribed as "Urban Notes" (15 Dec 2026) and then ignored as side talk.
# A first word that sounds like "open" followed by an app name is "open".
MISHEARD_OPEN = {"urban", "often", "oven", "hoping", "hopping", "opening", "oppen", "upon", "open up", "opened", "opens"}
COMMON_APPS = {
    "notes", "calculator", "safari", "chrome", "google chrome", "mail", "messages", "calendar",
    "reminders", "finder", "music", "photos", "maps", "facetime", "terminal", "settings",
    "system settings", "app store", "preview", "textedit", "pages", "numbers", "keynote",
    "slack", "spotify", "zoom", "whatsapp", "firefox", "arc", "notion", "contacts", "weather",
    "clock", "podcasts", "news", "stocks", "books", "freeform", "shortcuts", "activity monitor",
    "visual studio code", "vs code", "cursor", "discord", "figma", "word", "excel", "powerpoint",
}


def installed_apps() -> set[str]:
    """Lower-case names of the .app bundles on this Mac (empty elsewhere)."""
    import os
    names = set()
    for d in ("/Applications", "/System/Applications", "/System/Applications/Utilities",
              os.path.expanduser("~/Applications")):
        try:
            names.update(n[:-4].lower() for n in os.listdir(d) if n.endswith(".app"))
        except OSError:
            pass
    return names


_APPS: set[str] | None = None


def repair(text: str) -> str:
    """"Urban Notes." -> "Open Notes.": fix a misheard "open" before an app name."""
    global _APPS
    m = re.match(r"^(\W*(?:(?:okay|ok|so|um+|uh+|hey|please)[\s,]+)*)(\w+(?:\s+up)?)\s+(.+?)([.!?]*)$", text.strip(), re.I)
    if not m or m.group(2).lower() not in MISHEARD_OPEN:
        return text
    app = m.group(3).strip().lower()
    if app.startswith("the "):
        app = app[4:]
    if _APPS is None:
        _APPS = COMMON_APPS | installed_apps()
    if app not in _APPS:
        return text
    return f"{m.group(1)}Open {m.group(3).strip()}{m.group(4)}"


def trails_off(text: str) -> bool:
    """"Okay, can you" still has more coming. The recognizer often closes a
    fragment with "?" or ".", so look past closing punctuation (but not "...")."""
    t = text.rstrip()
    if not t.endswith(("...", "…")):
        t = t.rstrip("?.!\"'” ")
    return bool(INCOMPLETE_TAIL.search(t))


def norm(text: str) -> str:
    """Compare transcripts without case, punctuation or filler words."""
    t = FILLER.sub("", text.lower())
    return re.sub(r"[^\w@.']+", " ", t).strip(" .")


class Listener:
    def __init__(self, session, *, hangover_ms: int = 700, partial_every_s: float = 0.7,
                 incomplete_wait_s: float = 2.5, min_partial_words: int = 3):
        self.s = session
        self.vad = EnergyVAD(rate=RATE, hangover_ms=hangover_ms)
        self.partial_every_s = partial_every_s
        self.incomplete_wait_s = incomplete_wait_s
        self.min_partial_words = min_partial_words
        self.speaking = False
        self.utterance_start = 0.0
        self.last_partial_t = 0.0
        self.partial_task: asyncio.Task | None = None
        self.final_tasks: set[asyncio.Task] = set()
        self.pending_prefix = ""  # an incomplete request waiting for the rest
        self.pending_until = 0.0
        self.pending_timer: asyncio.Task | None = None
        self.early_open: str | None = None  # app opened from a partial
        self.spoken_since_end = False
        # Push to talk: every sample since the keys went down that no
        # utterance has claimed, so quiet speech the VAD missed still counts.
        self.raw = bytearray()
        self.finals_since_release = 0
        self.events: list[tuple[float, str, str]] = []  # (t, kind, text) for benches and logs
        self._stt = None
        self._decider = None

    # ------------------------------------------------------------------ deps
    @property
    def stt(self):
        if self._stt is None:
            self._stt = make_stt(self.s.cfg.stt, self.s.cfg)
        return self._stt

    @property
    def decider(self):
        if self._decider is None:
            try:
                self._decider = get_decider(self.s.cfg.decider, self.s.cfg)
            except Exception:
                self._decider = False
        return self._decider or None

    def _log(self, kind: str, text: str) -> None:
        self.events.append((self.s.clock.now(), kind, text))
        if self.s.telemetry:
            self.s.telemetry.event("listen", kind=kind, text=text[:300])
        # The app keeps this in ~/Library/Logs/Deep Dive/brain.log (owner-only).
        print(f"listen {kind}: {text[:160]}", file=sys.stderr, flush=True)

    def _level(self, pcm: bytes) -> None:
        """Every 5 s of audio, log how loud it was against the speech threshold,
        so "it never hears me" shows whether the microphone is too quiet."""
        db = rms_dbfs(pcm)
        if not getattr(self, "_heard_any", False):
            self._heard_any = True
            print(f"listen audio: first microphone chunk ({len(pcm)} bytes, {db:.0f} dBFS)", file=sys.stderr, flush=True)
        self._peak_db = max(getattr(self, "_peak_db", -120.0), db)
        self._level_n = getattr(self, "_level_n", 0) + len(pcm) // 2
        if self._level_n >= RATE * 5:
            gate = max(self.vad.min_db, self.vad.noise_db + self.vad.margin_db)
            print(f"listen level: loudest {self._peak_db:.0f} dBFS, speech starts above {gate:.0f} dBFS"
                  f"{' (speaking)' if self.speaking else ''}", file=sys.stderr, flush=True)
            self._peak_db, self._level_n = -120.0, 0

    def _spawn(self, coro) -> asyncio.Task:
        t = asyncio.get_running_loop().create_task(coro)
        self.final_tasks.add(t)
        t.add_done_callback(self.final_tasks.discard)
        return t

    # ----------------------------------------------------------------- audio
    def feed(self, pcm: bytes) -> None:
        if len(self.raw) < RATE * 2 * 60:
            self.raw.extend(pcm)
        self._level(pcm)
        for ev in self.vad.feed(pcm):
            if ev.kind == "start":
                self.speaking = True
                self.spoken_since_end = True
                self.utterance_start = time.monotonic()
                self.last_partial_t = time.monotonic()
                if self.pending_timer is not None:
                    self.pending_timer.cancel()  # the rest of the request is coming
                    self.pending_timer = None
            elif ev.kind == "speech":
                now = time.monotonic()
                if now - self.last_partial_t >= self.partial_every_s and (
                    self.partial_task is None or self.partial_task.done()
                ):
                    self.last_partial_t = now
                    self.partial_task = asyncio.get_running_loop().create_task(self._partial(ev.pcm))
            elif ev.kind == "end":
                self._end(ev.pcm, released=False)

    def released(self) -> None:
        """input.audio.end: the user let go of the talk keys."""
        if self.speaking:
            for ev in self.vad.flush():
                self._end(ev.pcm, released=True)
            self.speaking = False
        elif self.pending_prefix and not self.spoken_since_end:
            # Nothing new since the trailing-off part: act on what we have.
            self._fire_pending()
        elif not self.finals_since_release and self.raw:
            # The VAD heard nothing (a quiet voice): transcribe it all.
            self._spawn(self._final(bytes(self.raw), released=True))
        self.raw = bytearray()
        self.finals_since_release = 0
        self.vad = EnergyVAD(rate=RATE, hangover_ms=self.vad.hangover_ms)

    def _end(self, pcm: bytes, *, released: bool) -> None:
        self.speaking = False
        self.finals_since_release += 1
        self.raw = bytearray()
        self.spoken_since_end = False
        if self.partial_task is not None and not self.partial_task.done():
            self.partial_task.cancel()
        self._spawn(self._final(pcm, released=released))

    # -------------------------------------------------------------- partials
    async def _partial(self, pcm: bytes) -> None:
        try:
            text = (await self.stt.transcribe(pcm, RATE)).strip()
        except Exception:
            return
        if not text or not self.speaking:
            return
        heard = repair((self.pending_prefix + " " + text).strip())
        self._log("partial", heard)
        await self.s.heard_partial(heard)
        if len(norm(heard).split()) < self.min_partial_words and not self.s.instant_open(heard, dry=True):
            return
        if self.s.instant_open(heard, dry=True):
            if self.early_open is None:
                self.early_open = norm(heard)
                self._log("early_open", heard)
                await self.s.heard(heard, source="partial")
            return
        if self.s.speculating() or self.s.busy() or trails_off(heard):
            return
        p = await self._judge(heard, partial=True)
        if p is not None and p >= 0.85 and self.speaking:
            self._log("speculate", heard)
            await self.s.speculate(heard)

    # ---------------------------------------------------------------- finals
    async def _judge(self, text: str, *, partial: bool) -> float | None:
        """P(addressed to the computer and a complete request)."""
        d = self.decider
        if d is None:
            return 1.0
        try:
            context = self.s.judge_text(text) if hasattr(self.s, "judge_text") else text
            answers = await asyncio.wait_for(d.decide([dq.addressed_to_agent(), INTENT_COMPLETE], text=context), 4.0)
        except Exception:
            return None
        probs = [a.probability for a in answers if a.probability is not None]
        if len(probs) != 2:
            return None
        if not partial:
            self._log("judge", f"addressed={probs[0]:.2f} complete={probs[1]:.2f}: {text}")
        return min(probs) if partial else (probs[0], probs[1])

    async def _final(self, pcm: bytes, *, released: bool) -> None:
        try:
            text = (await self.stt.transcribe(pcm, RATE)).strip()
        except Exception as exc:
            self._log("stt_error", str(exc)[:200])
            await self.s.listen_error()
            return
        if self.pending_prefix:
            text = (self.pending_prefix + " " + text).strip()
            self.pending_prefix = ""
        fixed = repair(text)
        if fixed != text:
            self._log("repaired", f"{text} -> {fixed}")
            text = fixed
        if not norm(text):
            await self.s.not_heard()
            return
        if ACKNOWLEDGEMENT.match(norm(text)) and not self.pending_prefix:
            # "Done.", "thanks", "okay": talk around a task, never a request.
            self._log("final", text)
            self._log("ignored", text + " (acknowledgement)")
            await self.s.heard_partial(text, final=True)
            await self.s.not_heard(ignored=text)
            return
        self._log("final", text)
        await self.s.heard_partial(text, final=True)
        early, self.early_open = self.early_open, None
        if released:
            # Push to talk: the keys say it was for us and it is finished.
            await self.s.heard(text, source="final", opened_early=early)
            return
        from .session import STOP_WORDS
        if STOP_WORDS.match(norm(text)):
            # "Stop": no judge and no planning. With nothing running it does nothing.
            self._log("stop", text)
            await self.s.heard(text, source="final", opened_early=early)
            return
        trailing = trails_off(text)
        if not trailing and self.s.instant_command(text):
            # "open Notes", "search for ...": command-shaped, so it is for us
            # and finished. The judge would only add a second.
            self._log("instant", text)
            await self.s.heard(text, source="final", opened_early=early)
            return
        # Plan while the judge decides: nothing runs until the judge says yes.
        overlapped = False
        if not trailing and not early and not self.s.busy():
            await self.s.speculate(text, force=True)
            overlapped = self.s.speculating()
            if overlapped:
                self._log("speculate", text + " (final)")
        verdict = await self._judge(text, partial=False)
        if verdict is None:
            # No verdict (the decision model failed): never drop a request for
            # that. Command-shaped speech counts as for us; the rest asks the
            # offline heuristic.
            from ..decide.local import LocalDecider
            a = await LocalDecider().decide([dq.addressed_to_agent()], text=text)
            addressed, complete = (a[0].probability or 0.0), (0.0 if trailing else 1.0)
        else:
            addressed, complete = verdict
        if addressed < 0.5 and not early and not (self.s.speculating() and not overlapped):
            if overlapped:
                await self.s.drop_speculation()
            self._log("ignored", text)
            await self.s.not_heard(ignored=text)
            return
        if (trailing or complete < 0.4) and not early:
            if overlapped:
                await self.s.drop_speculation()
            self.pending_prefix = text
            self._log("waiting", text)
            self.pending_timer = asyncio.get_running_loop().create_task(self._pending_timeout(text))
            return
        await self.s.heard(text, source="final", opened_early=early)

    async def _pending_timeout(self, text: str) -> None:
        await asyncio.sleep(self.incomplete_wait_s)
        if self.pending_prefix == text and not self.speaking:
            self._fire_pending()

    def _fire_pending(self) -> None:
        text, self.pending_prefix = self.pending_prefix, ""
        if text:
            self._log("final", text + " (no more came)")
            self._spawn(self.s.heard(text, source="final"))

    async def close(self) -> None:
        tasks = [t for t in (self.partial_task, self.pending_timer, *self.final_tasks) if t is not None]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
