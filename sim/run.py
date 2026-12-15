"""Run the spoken scenarios against a real brain on the simulated desktop.

  python -m sim.run --label before --talk ptt --provider openrouter:openai/gpt-6.3-astra \
      --decider structured:openrouter:google/gemini-3.1-flash-lite --stt openrouter:google/gemini-3.1-flash-lite

Writes sim/results/<label>.jsonl (one line per run) and prints a table."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import statistics
import subprocess
import sys
import threading
import time
import wave
from http.server import ThreadingHTTPServer
from pathlib import Path

import httpx

from . import desktop, voices
from .client import SimApp
from .scenarios import BY_NAME, SCENARIOS
from .server import Handler

ROOT = Path(__file__).parent
RESULTS = ROOT / "results"
PY = str(Path(sys.executable))


def fixture_server() -> None:
    srv = ThreadingHTTPServer(("127.0.0.1", 8800), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()


def brain(args, runs: Path) -> subprocess.Popen:
    cmd = [PY, "-m", "deepdive.cli", "serve", "--port", "8765", "--runs-dir", str(runs),
           "--provider", args.provider, "--decider", args.decider, "--stt", args.stt]
    if args.config:
        cmd += ["--config", args.config]
    env = dict(os.environ, NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost")
    p = subprocess.Popen(cmd, env=env, stdout=open(runs / "brain.out", "a"), stderr=subprocess.STDOUT)
    for _ in range(100):
        try:
            import socket
            socket.create_connection(("127.0.0.1", 8765), 0.2).close()
            return p
        except OSError:
            time.sleep(0.1)
    raise RuntimeError("brain did not start; see brain.out")


def reset_desktop(start: list[str]) -> None:
    subprocess.run(["pkill", "-f", "sim-chrome-"], capture_output=True)
    time.sleep(0.6)
    desktop._profile = __import__("tempfile").mkdtemp(prefix="sim-chrome-")
    httpx.post("http://127.0.0.1:8800/reset")
    for app in start:
        desktop.open_app(app)
    desktop.sh("xdotool", "mousemove", "720", "450")
    time.sleep(1.2)


def telemetry(runs: Path, since: float) -> dict:
    files = [f for f in runs.glob("*.jsonl") if f.stat().st_mtime >= since]
    out = {"turns": 0, "decisions": 0, "decision_ms": [], "ttft_ms": [], "in_tok": 0, "out_tok": 0, "errors": []}
    for f in files:
        for line in f.read_text().splitlines():
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            t = ev.get("type")
            if t == "turn":
                out["turns"] += 1
            elif t == "decision":
                out["decisions"] += 1
                out["decision_ms"].append(ev.get("ms"))
            elif t == "decision_error":
                out["errors"].append("decision: " + ev.get("error", "")[:80])
            elif t == "turn_done":
                if ev.get("ttft_ms"):
                    out["ttft_ms"].append(round(ev["ttft_ms"]))
                out["in_tok"] += ev.get("input_tokens") or 0
                out["out_tok"] += ev.get("output_tokens") or 0
            elif t == "provider_error":
                out["errors"].append("provider: " + ev.get("error", "")[:120])
    return out


MUTATING = ("click", "double", "type", "press", "scroll", "drag", "open")


async def run_one(sc, talk: str, log) -> dict:
    reset_desktop(sc.start)
    app = SimApp(log=log)
    await app.connect()
    await asyncio.sleep(1.0)
    wav = str(voices.build(sc.speech))
    t_start = app.now()
    wall = time.time() - app.now()  # session time + wall = wall clock (for the video)
    spoken = []

    def note_speech(path, parts, end):
        with wave.open(path) as w:
            dur = w.getnframes() / w.getframerate()
        spoken.append({"wall": round(wall + end - dur, 3), "dur": round(dur, 3), "wav": path, "text": " ".join(p for p in parts if isinstance(p, str))})

    t_end = await app.speak(wav, talk=talk)
    note_speech(wav, sc.speech, t_end)
    later = []
    last_speech = [t_end]  # session time the latest speech ended
    for delay, parts in sc.later:
        async def say_later(delay=delay, parts=parts):
            await asyncio.sleep(max(0, t_end + delay - app.now()))
            w = str(voices.build(parts))
            last_speech[0] = await app.speak(w, talk=talk)
            note_speech(w, parts, last_speech[0])
        later.append(asyncio.create_task(say_later()))
    if sc.esc_at is not None:
        async def esc():
            await asyncio.sleep(max(0, t_end + sc.esc_at - app.now()))
            await app.escape_twice()
        later.append(asyncio.create_task(esc()))
    # Done: the brain went back to Listening after working, every line has
    # been said and heard (5 s after the last speech, so its transcript and
    # any reaction have arrived), and nothing new for 3 s.
    deadline = t_end + sc.timeout_s
    busy_seen = False
    t_done = None
    while app.now() < deadline:
        await asyncio.sleep(0.2)
        labels = [(t, d.get("label")) for t, k, d in app.events if k == "computer.label.updated" and t > t_start]
        if any(l in ("Thinking", "Working", "Waiting for you") for _, l in labels):
            busy_seen = True
        if busy_seen and labels and labels[-1][1] == "Listening" and all(t.done() for t in later):
            finals = [t for t, k, d in app.events if k == "live.transcript" and d.get("final") and t > t_start]
            last_t = max([labels[-1][0]] + [t for t, *_ in app.actions] + finals)
            if app.now() - last_speech[0] > 5 and app.now() - last_t > 3:
                t_done = labels[-1][0]
                break
        if not busy_seen and sc.name == "side-talk" and app.now() > t_end + 12:
            break
    for t in later:
        t.cancel()
    await asyncio.gather(*later, return_exceptions=True)
    state = httpx.get("http://127.0.0.1:8800/state").json()
    acts = [(t, l) for t, l, ok in app.actions if l.split()[0] in MUTATING]
    first = acts[0][0] if acts else None
    errors = [d for t, k, d in app.events if k == "error"]
    await app.close()
    ok = bool(sc.check(state))
    return {
        "scenario": sc.name, "talk": talk, "ok": ok,
        "speech_s": round(t_end - t_start, 2),
        "first_action_after_speech_s": None if first is None else round(first - t_end, 2),
        "done_after_speech_s": None if t_done is None else round(t_done - t_end, 2),
        "timed_out": t_done is None and busy_seen,
        "actions": [l for _, l in acts], "n_actions": len(acts),
        "confirms": [s for _, s in app.confirms], "brain_errors": errors, "state": state,
        "timeline": {
            "speech": spoken,
            "labels": [(round(wall + t, 3), d.get("label")) for t, k, d in app.events if k == "computer.label.updated"],
            "heard": [(round(wall + t, 3), d.get("text"), bool(d.get("final"))) for t, k, d in app.events
                      if k == "live.transcript" and d.get("role") == "user"],
            "confirms": [(round(wall + t, 3), c) for t, c in app.confirms],
            "actions": [(round(wall + t, 3), l) for t, l, ok in app.actions],
        },
    }


def table(rows: list[dict]) -> str:
    out = [f"{'scenario':22} {'ok':>5} {'first act':>9} {'done':>7} {'turns':>5} {'acts':>4}"]
    by = {}
    for r in rows:
        by.setdefault(r["scenario"], []).append(r)
    for name, rs in by.items():
        okn = sum(r["ok"] for r in rs)

        def med(key):
            v = [r[key] for r in rs if r.get(key) is not None]
            return f"{statistics.median(v):.1f}" if v else "-"
        out.append(f"{name:22} {okn}/{len(rs):<3} {med('first_action_after_speech_s'):>9} {med('done_after_speech_s'):>7} "
                   f"{med('turns'):>5} {med('n_actions'):>4}")
    oks = sum(r["ok"] for r in rows)
    out.append(f"{'TOTAL':22} {oks}/{len(rows)}")
    return "\n".join(out)


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", required=True)
    ap.add_argument("--talk", choices=["ptt", "handsfree"], default="ptt")
    ap.add_argument("--provider", default="openrouter:openai/gpt-6.3-astra")
    ap.add_argument("--decider", default="structured:openrouter:google/gemini-3.1-flash-lite")
    ap.add_argument("--stt", default="openrouter:google/gemini-3.1-flash-lite")
    ap.add_argument("--config")
    ap.add_argument("--only", help="comma list of scenario names")
    ap.add_argument("--skip", default="")
    ap.add_argument("-n", type=int, default=1, help="repeats per scenario")
    ap.add_argument("--record", help="record the screen to this mp4")
    ap.add_argument("-v", action="store_true")
    args = ap.parse_args()
    RESULTS.mkdir(exist_ok=True)
    runs = RESULTS / f"runs-{args.label}"
    runs.mkdir(exist_ok=True)
    fixture_server()
    desktop.start()
    rec = None
    if args.record:
        rec = subprocess.Popen(["ffmpeg", "-y", "-loglevel", "error", "-f", "x11grab", "-framerate", "15", "-video_size",
                                f"{desktop.W}x{desktop.H}", "-i", desktop.DISPLAY, "-c:v", "libx264", "-preset", "ultrafast",
                                "-pix_fmt", "yuv420p", args.record], stdin=subprocess.PIPE)
        rec_start = time.time()
    b = brain(args, runs)
    names = args.only.split(",") if args.only else [s.name for s in SCENARIOS]
    skip = set(filter(None, args.skip.split(",")))
    rows = []
    out = open(RESULTS / f"{args.label}.jsonl", "a")
    try:
        for i in range(args.n):
            for name in names:
                if name in skip:
                    continue
                sc = BY_NAME[name]
                since = time.time()
                log = (lambda m: print("   ", m, flush=True)) if args.v else None
                try:
                    r = await asyncio.wait_for(run_one(sc, args.talk, log), sc.timeout_s + 40)
                except Exception as exc:
                    r = {"scenario": name, "talk": args.talk, "ok": False, "harness_error": f"{type(exc).__name__}: {exc}"}
                await asyncio.sleep(0.5)
                r.update({k: v for k, v in telemetry(runs, since).items()})
                r.update(label=args.label, provider=args.provider, rep=i)
                rows.append(r)
                out.write(json.dumps(r) + "\n")
                out.flush()
                print(f"{name:22} {'OK ' if r['ok'] else 'BAD'} first={r.get('first_action_after_speech_s')} "
                      f"done={r.get('done_after_speech_s')} turns={r.get('turns')} acts={r.get('actions')} "
                      f"conf={r.get('confirms')} err={(r.get('brain_errors') or r.get('harness_error') or '')} {r.get('errors') or ''}", flush=True)
    finally:
        b.send_signal(signal.SIGINT)
        try:
            b.wait(5)
        except Exception:
            b.kill()
        if rec:
            rec.communicate(b"q")
            # sim/video.py adds the voice and captions from this.
            Path(args.record + ".json").write_text(json.dumps(
                {"start": rec_start, "runs": [{"scenario": r["scenario"], "ok": r["ok"], **r.get("timeline", {})}
                                              for r in rows]}))
        subprocess.run(["pkill", "-f", "sim-chrome-"], capture_output=True)
        desktop.stop()
    print()
    print(table(rows))


if __name__ == "__main__":
    asyncio.run(main())
