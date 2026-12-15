"""Hands-free listening, early start, "stop" and redirects (server/hearing.py).
Synthesized PCM and a fake recognizer; no microphone, network or real input."""

import asyncio
import json
import math
import struct
from contextlib import asynccontextmanager

from ws_test_server import socket_dir, ws_connection

from deepdive import instant
from deepdive.config import Config
from deepdive.providers.fake import FakeProvider
from deepdive.server import Hub
from deepdive.server.hearing import INCOMPLETE_TAIL, norm, trails_off
from deepdive.server.session import HEADER, STOP_WORDS

from test_server import ack, frame, send, until

CHUNK = 24000 * 2 // 50  # 20 ms of PCM16 at 24 kHz


def tone(seconds: float) -> bytes:
    n = CHUNK // 2
    one = b"".join(struct.pack("<h", int(8000 * math.sin(i / 6))) for i in range(n))
    return one * int(seconds * 50)


async def mic(ws, pcm: bytes, seq=[0]):
    """Stream like the app's open microphone: 20 ms chunks, a little faster than real time."""
    for i in range(0, len(pcm), CHUNK):
        seq[0] += 1
        await ws.send(HEADER.pack(2, 0, seq[0]) + pcm[i:i + CHUNK])
        await asyncio.sleep(0.002)


@asynccontextmanager
async def app(stt="fake:open Notes", mode="drive", **cfg):
    hub = Hub(Config(provider="fake", decider="fake", stt=stt, listen_hangover_ms=200,
                     listen_partial_every_s=60, **cfg))
    with socket_dir() as tmp:
        async with ws_connection(hub.websocket, tmp + "/ws") as ws:
            await send(ws, "session.create", mode=mode, modes=["dry-run", "background", "drive"], drive_consent=True)
            await until(ws, "session.created")
            await ws.send(frame())
            await send(ws, "media.frame.meta", seq=17, display=7)
            s = next(iter(hub.sessions))
            await s.ring.wait_first()
            yield ws, s


def test_hands_free_request_runs_without_audio_end():
    async def run():
        async with app() as (ws, s):
            await mic(ws, bytes(CHUNK * 10) + tone(0.6) + bytes(CHUNK * 20))
            heard = await until(ws, "live.transcript", role="user", final=True)
            assert heard["text"] == "open Notes"
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["line"] == 'open "Notes"'
            await ack(ws, c)

    asyncio.run(run())


def test_push_to_talk_still_works_for_a_quiet_voice():
    async def run():
        async with app() as (ws, s):
            await mic(ws, bytes(CHUNK * 50))  # below the speech threshold
            await send(ws, "input.audio.end")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["line"] == 'open "Notes"'

    asyncio.run(run())


def test_side_talk_is_ignored(monkeypatch):
    monkeypatch.setenv("DEEPDIVE_FAKE_ANSWERS", json.dumps({"addressed_to_agent": 0.1, "intent_complete": 0.9}))

    async def run():
        # Not command-shaped, so the judge decides (an instant command skips it).
        async with app(stt="fake:are you coming to dinner tonight") as (ws, s):
            await mic(ws, tone(0.6) + bytes(CHUNK * 20))
            await until(ws, "live.transcript", final=True)
            for _ in range(50):
                if any(k == "ignored" for _, k, _ in s.listener.events):
                    break
                await asyncio.sleep(0.05)
            await asyncio.sleep(0.1)
            assert any(k == "ignored" for _, k, _ in s.listener.events)
            # Planning may have started while the judge ran; it is dropped, and nothing ran.
            assert not s.busy() and not s.speculating()

    asyncio.run(run())


def test_instant_command_skips_the_judge(monkeypatch):
    # A judge that would say "not for you" is never asked about "open Notes".
    monkeypatch.setenv("DEEPDIVE_FAKE_ANSWERS", json.dumps({"addressed_to_agent": 0.1, "intent_complete": 0.9}))

    async def run():
        async with app() as (ws, s):
            await mic(ws, tone(0.6) + bytes(CHUNK * 20))
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["line"] == 'open "Notes"'
            assert any(k == "instant" for _, k, _ in s.listener.events)

    asyncio.run(run())


def test_trailing_off_waits_for_the_rest(monkeypatch):
    monkeypatch.setenv("DEEPDIVE_FAKE_ANSWERS", json.dumps({"addressed_to_agent": 0.9, "intent_complete": 0.2}))

    async def run():
        async with app(stt="fake:okay can you") as (ws, s):
            await mic(ws, tone(1.2) + bytes(CHUNK * 20))
            await asyncio.sleep(0.2)
            assert s.listener.pending_prefix == "okay can you" and not s.busy()

    asyncio.run(run())


def test_stop_words_and_redirect():
    assert STOP_WORDS.match(norm("Stop!")) and STOP_WORDS.match(norm("okay, never mind"))
    assert STOP_WORDS.match(norm("No, stop it.")) and not STOP_WORDS.match(norm("stop the music in Spotify"))

    async def run():
        planner = FakeProvider(script=["wait 3000\n", 'done "ok"\n'])
        async with app(mode="dry-run") as (ws, s):
            import deepdive.server.session as session_mod

            orig = session_mod.get_provider
            session_mod.get_provider = lambda *_: planner
            try:
                await s.start("search for flights to Bali in the travel app")
                assert s.busy()
                await s.heard("Actually, make that Tokyo.")
                title = s.tasks.get(s.current).title
                assert title.startswith("Actually, make that Tokyo.") and "flights to Bali" in title
                await s.heard("Stop.")
                assert not s.busy()
            finally:
                session_mod.get_provider = orig

    asyncio.run(run())


def test_speculative_start_runs_nothing_until_the_final_transcript():
    async def run():
        planner = FakeProvider(script=['click 4 6\ndone "ok"\n'])
        async with app(mode="dry-run") as (ws, s):
            import deepdive.server.session as session_mod

            orig = session_mod.get_provider
            session_mod.get_provider = lambda *_: planner
            try:
                await s.speculate("turn on dark mode")
                assert s.speculating()
                await asyncio.sleep(0.3)
                assert planner.calls and not s.acted  # it planned, nothing was sent
                await s.heard("Turn on dark mode.")
                c = (await until(ws, "computer.commands"))["cmds"][0]
                assert c["line"] == "click 4 6"
            finally:
                session_mod.get_provider = orig

    asyncio.run(run())


def test_speculation_that_was_not_the_whole_request_is_replanned():
    async def run():
        planner = FakeProvider(script=['click 4 6\ndone "ok"\n'])
        async with app(mode="dry-run") as (ws, s):
            import deepdive.server.session as session_mod

            orig = session_mod.get_provider
            session_mod.get_provider = lambda *_: planner
            try:
                await s.speculate("turn on dark mode")
                await asyncio.sleep(0.1)
                await s.heard("Turn on dark mode and night shift.")
                assert s.spec_text is None and s.tasks.get(s.current).title == "Turn on dark mode and night shift."
            finally:
                session_mod.get_provider = orig

    asyncio.run(run())


def test_web_search_is_instant_and_uses_the_configured_page():
    m = instant.match("Search for koala facts.")
    assert m.kind == "search" and m.text == "koala facts"
    assert instant.plan(m, 10, 10, url_template="http://127.0.0.1:8800/search?q={q}") == [
        'open "http://127.0.0.1:8800/search?q=koala+facts"']
    assert instant.match("search for best hikes in Tasmania").text == "best hikes in Tasmania"
    for tasky in ("search for cats in Safari", "search youtube for cats", "search for cats and open the first one"):
        assert instant.match(tasky) is None
    assert instant.match("Can you open my music app please?").text == "music"


def test_trailing_words_mark_an_unfinished_request():
    for t in ("Okay, can you", "open notes and", "email Sam, um", "so..."):
        assert INCOMPLETE_TAIL.search(t), t
    for t in ("Open Notes.", "turn off Bluetooth", "play Here Comes the Sun"):
        assert not INCOMPLETE_TAIL.search(t), t


def test_trailing_off_looks_past_closing_punctuation():
    assert trails_off("Okay, can you?") and trails_off("Open the.") and trails_off("um...")
    assert not trails_off("Open Notes.") and not trails_off("Can you open Notes?")


def test_openrouter_only_setup_still_hears(monkeypatch):
    from deepdive.audio.stt import OpenRouterTranscription, make_stt
    from deepdive.config import Config
    for name in ("OPENAI_API_KEY", "DEEPDIVE_OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    cfg = Config()
    if cfg.api_key("openai"):
        return  # another env var supplies an OpenAI key here
    assert isinstance(make_stt("openai:gpt-4o-mini-transcribe", cfg), OpenRouterTranscription)


def test_acknowledgements_are_not_requests():
    from deepdive.server.hearing import ACKNOWLEDGEMENT
    for t in ("done", "thanks", "ok thanks", "thank you", "all done", "cool"):
        assert ACKNOWLEDGEMENT.match(norm(t)), t
    for t in ("yes", "no", "done with the email send it", "open notes"):
        assert not ACKNOWLEDGEMENT.match(norm(t)), t


def test_misheard_open_before_an_app_is_repaired():
    from deepdive.server.hearing import repair
    assert repair("Urban Notes.") == "Open Notes."
    assert repair("often calculator") == "Open calculator"
    assert repair("Okay, hoping Safari") == "Okay, Open Safari"
    # Not an app, or not a misheard verb: left alone.
    assert repair("Urban planning is hard") == "Urban planning is hard"
    assert repair("I often notes") == "I often notes"
    assert repair("Open Notes") == "Open Notes"


def test_fresh_frame_failure_names_screen_recording():
    from deepdive.server.session import task_failed
    assert "Screen Recording" in task_failed(ValueError("waiting for a fresh frame"))
    assert task_failed(RuntimeError("boom")) == "Task failed"


def test_lone_stop_with_nothing_running_does_nothing(monkeypatch):
    monkeypatch.setenv("DEEPDIVE_FAKE_ANSWERS", json.dumps({"addressed_to_agent": 0.8, "intent_complete": 0.9}))

    async def run():
        async with app(stt="fake:Stop.") as (ws, s):
            await mic(ws, tone(0.6) + bytes(CHUNK * 20))
            await asyncio.sleep(0.3)
            kinds = [k for _, k, _ in s.listener.events]
            assert "stop" in kinds and "judge" not in kinds and "speculate" not in kinds
            assert not s.busy() and s.tasks.db.execute("select count(*) from tasks").fetchone()[0] == 0

    asyncio.run(run())


def test_open_chrome_means_google_chrome():
    from deepdive import instant
    assert instant.match("Could you open Chrome?") is None or instant.match("open Chrome").text == "Google Chrome"
    assert instant.match("open Chrome").text == "Google Chrome"
    assert instant.match("open Notes").text == "Notes"
