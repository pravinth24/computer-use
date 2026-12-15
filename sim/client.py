"""An emulated DeepDive.app for Linux: speaks the brain's protocol
(protocol/deepdive-protocol.v1.json) like the macOS client does, with the
simulated desktop (desktop.py) as its screen, xdotool as its hands and a WAV
file as its microphone.

talk="ptt": push to talk (hold ⌃Space): stream the request, then
input.audio.end, as the app does today.
talk="handsfree": the mic stays open (silence, the request, silence), no
input.audio.end: the brain finds the end of speech itself.
"""
from __future__ import annotations

import asyncio
import io
import json
import struct
import time
import wave

import mss
import websockets
from PIL import Image, ImageChops

from deepdive.commands import parse_line

from . import desktop

HEADER = struct.Struct(">BdI")
FRAME_W, FRAME_H = 1280, 800
SX, SY = desktop.W / FRAME_W, desktop.H / FRAME_H
KEYMAP = {"cmd": "ctrl", "command": "ctrl", "return": "Return", "enter": "Return", "esc": "Escape", "escape": "Escape",
          "tab": "Tab", "space": "space", "delete": "BackSpace", "backspace": "BackSpace", "up": "Up", "down": "Down",
          "left": "Left", "right": "Right", "option": "alt", "opt": "alt", "pageup": "Prior", "pagedown": "Next",
          "home": "Home", "end": "End", "forwarddelete": "Delete"}


def xkey(combo: list[str]) -> str:
    return "+".join(KEYMAP.get(k.lower(), k) for k in combo)


class SimApp:
    def __init__(self, url="ws://127.0.0.1:8765/v1/session", mode="drive", confirm_after_s=3.0, log=None):
        self.url, self.mode, self.confirm_after_s = url, mode, confirm_after_s
        self.ws = None
        self.seq = 0
        self.audio_seq = 0
        self.t0 = time.monotonic()
        self.events: list[tuple[float, str, dict]] = []  # (t, type, data) from the brain
        self.actions: list[tuple[float, str, bool]] = []  # (t, line, ok)
        self.confirms: list[tuple[float, str]] = []
        self.log = log or (lambda *_: None)
        self._last_jpeg = b""
        self._last_sent = 0.0
        self._tasks: list[asyncio.Task] = []
        self.closed = False

    def now(self) -> float:
        return time.monotonic() - self.t0

    async def send(self, kind: str, **data) -> None:
        await self.ws.send(json.dumps({"type": kind, "data": data}))

    async def connect(self) -> None:
        self.ws = await websockets.connect(self.url, max_size=8 << 20)
        await self.send("session.create", client="sim/1", mode=self.mode, modes=["dry-run", "background", "drive"],
                        displays=[{"id": 1, "width_pt": desktop.W, "height_pt": desktop.H, "scale": 1, "origin": [0, 0]}],
                        input_backend="xtest", capabilities=[], drive_consent=True, capture="screen", confirmations=True)
        self._tasks = [asyncio.create_task(self._recv()), asyncio.create_task(self._frames())]
        await self.state()

    async def close(self) -> None:
        self.closed = True
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        if self.ws:
            await self.ws.close()

    async def state(self) -> None:
        loc = desktop.sh("xdotool", "getmouselocation", "--shell")
        p = dict(line.split("=") for line in loc.splitlines() if "=" in line)
        await self.send("client.state", held=[], frontmost_app=desktop.front(),
                        pointer={"x": float(p.get("X", 0)), "y": float(p.get("Y", 0))})

    # ------------------------------------------------------------- screen
    def grab(self) -> tuple[bytes, list[int]]:
        """A JPEG of the screen, and the changed rectangle since the last grab
        in frame pixels ([] = unchanged), like the app's FrameMeta.changed_rect."""
        with mss.mss(display=desktop.DISPLAY) as m:
            shot = m.grab(m.monitors[1])
        im = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX").resize((FRAME_W, FRAME_H), Image.BILINEAR)
        prev, self._last_im = getattr(self, "_last_im", None), im
        rect: list[int] = [0, 0, FRAME_W, FRAME_H]
        if prev is not None:
            # Small differences are JPEG/scaling noise, not a change.
            box = ImageChops.difference(prev, im).convert("L").point(lambda v: 255 if v > 24 else 0).getbbox()
            rect = [] if box is None else [box[0], box[1], box[2] - box[0], box[3] - box[1]]
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=70)
        return buf.getvalue(), rect

    async def _frames(self) -> None:
        while not self.closed:
            try:
                jpeg, rect = await asyncio.to_thread(self.grab)
                if rect or self.now() - self._last_sent > 2.0:
                    self.seq += 1
                    await self.ws.send(HEADER.pack(1, self.now(), self.seq) + jpeg)
                    # Whole-screen capture: the app sends no window count, only the change.
                    await self.send("media.frame.meta", seq=self.seq, width=FRAME_W, height=FRAME_H, display=1, scale=1,
                                    changed_rect=rect)
                    self._last_jpeg, self._last_sent = jpeg, self.now()
            except websockets.ConnectionClosed:
                return
            await asyncio.sleep(0.25)  # 4 fps, like the app's default

    # -------------------------------------------------------------- voice
    async def _push(self, data: bytes) -> None:
        self.audio_seq += 1
        await self.ws.send(HEADER.pack(2, self.now(), self.audio_seq) + data)

    def open_mic(self) -> None:
        """Hands-free: the mic streams from now on, silence unless speaking."""
        self._speech = bytearray()
        self._spoken = asyncio.Event()
        self._tasks.append(asyncio.create_task(self._mic()))

    async def _mic(self) -> None:
        chunk = 24000 * 2 // 50  # 20 ms
        start, n = time.monotonic(), 0
        while not self.closed:
            if self._speech:
                data = bytes(self._speech[:chunk]).ljust(chunk, b"\0")
                del self._speech[:chunk]
                if not self._speech:
                    self._speech_end = self.now() + 0.02
                    self._spoken.set()
            else:
                data = b"\0" * chunk
            try:
                await self._push(data)
            except websockets.ConnectionClosed:
                return
            n += 1
            await asyncio.sleep(max(0, start + n * 0.02 - time.monotonic()))

    async def speak(self, wav_path: str, *, talk: str) -> float:
        """Say a WAV into the microphone, in real time. Returns the session
        time the speech ended."""
        with wave.open(wav_path) as w:
            assert w.getframerate() == 24000 and w.getsampwidth() == 2 and w.getnchannels() == 1
            pcm = w.readframes(w.getnframes())
        if talk == "handsfree":
            if not hasattr(self, "_speech"):
                self.open_mic()
                await asyncio.sleep(0.5)
            self._spoken.clear()
            self._speech.extend(pcm)
            await self._spoken.wait()
            return self._speech_end
        chunk = 24000 * 2 // 50
        start, n = time.monotonic(), 0
        for i in range(0, len(pcm), chunk):
            await self._push(pcm[i:i + chunk])
            n += 1
            await asyncio.sleep(max(0, start + n * 0.02 - time.monotonic()))
        ended = self.now()
        await asyncio.sleep(0.15)  # letting go of the keys
        await self.send("input.audio.end", pointer=None)
        return ended

    async def type_text(self, text: str) -> None:
        await self.send("input.text.append", text=text)

    async def escape_twice(self) -> None:
        """Esc twice: the app sends a nack with scope escape."""
        await self.send("computer.input.nack", scope="escape", reason="esc_twice")

    # -------------------------------------------------------- brain events
    async def _recv(self) -> None:
        try:
            async for raw in self.ws:
                if isinstance(raw, bytes):
                    continue
                ev = json.loads(raw)
                kind, data = ev["type"], ev["data"]
                self.events.append((self.now(), kind, data))
                if kind == "computer.commands":
                    asyncio.create_task(self._run_cmds(data["cmds"]))
                elif kind == "confirm.request":
                    asyncio.create_task(self._confirm(data))
                elif kind in ("say", "error", "computer.label.updated"):
                    self.log(f"{self.now():6.2f} {kind} {json.dumps(data)[:160]}")
        except websockets.ConnectionClosed:
            pass

    async def _confirm(self, d) -> None:
        """The app's pill: a short countdown, then it goes ahead."""
        self.confirms.append((self.now(), d["summary"]))
        self.log(f"{self.now():6.2f} confirm {d['summary']!r} (countdown {min(d['countdown_s'], 10)} s)")
        await asyncio.sleep(min(self.confirm_after_s, d["countdown_s"]))
        await self.send("confirm.reply", confirm_id=d["confirm_id"], approved=True)

    async def _run_cmds(self, cmds) -> None:
        results = []
        for c in cmds:
            ok, err = await asyncio.to_thread(self.execute, c)
            self.actions.append((self.now(), c["line"], ok))
            self.log(f"{self.now():6.2f} act  {c['line']}" + ("" if ok else f"  ERROR {err}"))
            r = {"cmd_id": c["cmd_id"], "ok": ok, "at": self.now()}
            if err:
                r["error"] = err
            results.append(r)
        await self.send("computer.command.results", results=results)
        await self.state()

    def execute(self, c) -> tuple[bool, str | None]:
        cmd = parse_line(c["line"], width=FRAME_W, height=FRAME_H)
        if cmd is None or not hasattr(cmd, "verb"):
            return False, "unparsed"
        a = cmd.args
        t = c.get("target")

        def at(x, y):
            return str(round(x * SX)), str(round(y * SY))

        sh = desktop.sh
        v = cmd.verb
        if v == "open" and a["text"].startswith(("https://", "http://")):
            desktop.open_url(a["text"])  # the default browser, like `open URL` on a Mac
            time.sleep(0.6)
            return True, None
        if v == "open":
            err = desktop.open_app(a["text"])
            return (err is None), ("open_not_found" if err else None)
        if v in ("click", "double", "move"):
            x, y = (t["x"], t["y"]) if t else (a["x"], a["y"])
            sh("xdotool", "mousemove", *at(x, y))
            if v == "move":
                return True, None
            button = {"left": "1", "middle": "2", "right": "3"}.get(a.get("button", "left"), "1")
            sh("xdotool", "click", "--repeat", "2" if v == "double" else str(a.get("count", 1)), button)
            return True, None
        if v == "type":
            sh("xdotool", "type", "--delay", "8", a["text"])
            return True, None
        if v == "press":
            sh("xdotool", "key", xkey(a["keys"]))
            return True, None
        if v == "scroll":
            sh("xdotool", "mousemove", *at(a["x"], a["y"]))
            dy = a.get("dy", 0)
            n = max(1, min(15, abs(int(dy)) // 40 or 1))
            sh("xdotool", "click", "--repeat", str(n), "5" if dy > 0 else "4")
            return True, None
        if v == "drag":
            sh("xdotool", "mousemove", *at(a["x1"], a["y1"]), "mousedown", "1", "mousemove", *at(a["x2"], a["y2"]), "mouseup", "1")
            return True, None
        if v == "wait":
            time.sleep(min(a.get("ms", 0), 5000) / 1000)
            return True, None
        return True, None  # say, done, note, task, ink: nothing to post
