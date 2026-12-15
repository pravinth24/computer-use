"""Print what the brain heard and did for each run of a label (listen events, decisions, turns)."""
import json, sys
from pathlib import Path
runs = Path(__file__).parent / "results" / f"runs-{sys.argv[1]}"
only = set(sys.argv[2:])
for f in sorted(runs.glob("*.jsonl"), key=lambda p: p.stat().st_mtime):
    lines = [json.loads(l) for l in f.read_text().splitlines() if l.strip()]
    if not lines: continue
    print("=" * 20, f.name)
    for ev in lines:
        t = ev.get("type")
        if t == "listen":
            print(f"  {ev.get('t', 0):6.2f} listen {ev['kind']}: {ev['text'][:120]}")
        elif t == "task_start":
            print(f"  {ev.get('t', 0):6.2f} task_start {ev}")
        elif t == "turn":
            print(f"  {ev.get('t', 0):6.2f} turn {ev['turn']}")
        elif t == "turn_done":
            print(f"  {ev.get('t', 0):6.2f} turn_done ttft={ev.get('ttft_ms')} text={ev.get('text','')[:200]!r}")
        elif t == "decision":
            print(f"  {ev.get('t', 0):6.2f} decision {ev.get('ms')}ms {[ (a.get('name'), a.get('probability', a.get('score'))) for a in ev.get('answers', [])]}")
        elif t in ("provider_error", "decision_error", "early_done", "interrupt", "asked", "run_done"):
            print(f"  {ev.get('t', 0):6.2f} {t} {json.dumps(ev)[:200]}")
