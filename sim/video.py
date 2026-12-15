"""Add the spoken requests and captions to a `sim.run --record` screen recording.

    python -m sim.video sim/results/demo.mp4 out.mp4

Reads demo.mp4.json (written by sim.run): when each line was said, what the
brain heard, its status labels (Listening / Thinking / Working), confirms and
actions. The top pill stands in for Deep Dive's bar; the Mac app draws its own.
"""
import json
import subprocess
import sys
import tempfile
from pathlib import Path

FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


def main(src: str, out: str) -> None:
    meta = json.loads(Path(src + ".json").read_text())
    t0 = meta["start"]
    tmp = Path(tempfile.mkdtemp(prefix="simvideo-"))
    n = [0]

    def textfile(s: str) -> str:
        n[0] += 1
        p = tmp / f"t{n[0]}.txt"
        p.write_text(s.replace("%", "%%"))
        return str(p)

    filters = []

    def draw(text, a, b, *, y, size=30, color="white", box="0x1a1a2ecc", bold=False, x="(w-text_w)/2"):
        if b <= a or not text:
            return
        filters.append(
            f"drawtext=fontfile={BOLD if bold else FONT}:textfile={textfile(text)}:fontsize={size}:fontcolor={color}"
            f":box=1:boxcolor={box}:boxborderw=16:x={x}:y={y}:enable='between(t,{a:.2f},{b:.2f})'"
        )

    audio = []
    runs = meta["runs"]
    for i, r in enumerate(runs):
        start = min([s["wall"] for s in r.get("speech", [])] or [t0]) - t0
        end = (runs[i + 1]["speech"][0]["wall"] - t0 - 1.0) if i + 1 < len(runs) and runs[i + 1].get("speech") else start + 40
        title = f"{i + 1}. {r['scenario'].replace('-', ' ')}"
        draw(title, max(0, start - 1.0), end, y=24, size=24, x="24", box="0x00000088")
        for s in r.get("speech", []):
            a = s["wall"] - t0
            audio.append((s["wav"], a))
            draw(f"You: “{s['text']}”", a, a + s["dur"] + 2.5, y="h-110", size=30, box="0x2b59c3ee")
        # The bar: the brain's own label, then what it heard as it heard it.
        labels = [(t - t0, l) for t, l in r.get("labels", [])]
        labels.append((end, None))
        for (a, l), (b, _) in zip(labels, labels[1:]):
            if l:
                draw(f"● {l}", max(a, start - 0.5), min(b, end), y=70, size=26, bold=True,
                     box={"Listening": "0x2e7d32ee", "Thinking": "0x6a1b9aee", "Working": "0xef6c00ee"}.get(l, "0x37474fee"))
        heard = [(t - t0, txt, fin) for t, txt, fin in r.get("heard", [])]
        for j, (a, txt, fin) in enumerate(heard):
            b = heard[j + 1][0] if j + 1 < len(heard) else a + 3
            draw(("Heard: " if fin else "Hearing: ") + txt, a, min(b, a + 4, end), y=130, size=22, box="0x000000aa")
        for t, summary in r.get("confirms", []):
            a = t - t0
            draw(f"Confirm: {summary}  (runs in 3 s unless you say stop)", a, a + 3, y="h-190", size=26,
                 box="0xc62828ee")
    vf = ",".join(filters) or "null"
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", src]
    for wav, _ in audio:
        cmd += ["-i", wav]
    if audio:
        parts = [f"[{k + 1}:a]adelay={int(max(0, a) * 1000)}:all=1[a{k}]" for k, (_, a) in enumerate(audio)]
        mix = "".join(f"[a{k}]" for k in range(len(audio)))
        fc = f"[0:v]{vf}[v];" + ";".join(parts) + f";{mix}amix=inputs={len(audio)}:normalize=0[a]"
        cmd += ["-filter_complex", fc, "-map", "[v]", "-map", "[a]", "-c:a", "aac", "-b:a", "128k"]
    else:
        cmd += ["-vf", vf]
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-pix_fmt", "yuv420p", "-movflags", "+faststart", out]
    subprocess.run(cmd, check=True)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
