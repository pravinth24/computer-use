"""Spoken tasks on the simulated desktop, each with a start state and an
outcome check against what the fixture apps report."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable


@dataclass
class Scenario:
    name: str
    speech: list  # words and pauses (seconds) for voices.build
    check: Callable[[dict], bool]
    start: list[str] = field(default_factory=list)  # apps to open first; the last is in front
    # Extra speech while it works: (seconds after the first speech ends, parts).
    later: list[tuple[float, list]] = field(default_factory=list)
    esc_at: float | None = None  # Esc twice this long after the speech ends
    needs_confirm: bool = False  # sending or deleting: the pill must show
    timeout_s: float = 75.0


def notes(s):
    return [n.lower() for n in s.get("notes", {}).get("notes", [])]


SCENARIOS = [
    Scenario("open-app", ["Open Notes."], lambda s: "notes" in s, start=["Music"]),
    Scenario("open-app-polite", ["Can you open my music app please?"], lambda s: "music" in s, start=["Notes"]),
    Scenario("search", ["Search for koala facts."],
             lambda s: "koala" in s.get("browser", {}).get("query", "").lower(), start=["Notes"]),
    Scenario("new-note", ["Make a new note that says buy milk and eggs."],
             lambda s: any("milk" in n and "eggs" in n for n in notes(s)), start=["Notes"]),
    Scenario("play-song", ["Play Here Comes the Sun."],
             lambda s: s.get("music", {}).get("playing") == "Here Comes the Sun", start=["Music"]),
    Scenario("settings-toggle", ["Turn on dark mode."],
             lambda s: s.get("settings", {}).get("Dark mode") is True, start=["System Settings"]),
    Scenario("cross-app", ["Open Notes and write a note saying call mum at six."],
             lambda s: any(("mum" in n or "mom" in n) and ("six" in n or "6" in n) for n in notes(s)), start=["Music"]),
    Scenario("hesitant", ["Okay, can you", 1.3, "um, turn off Bluetooth?"],
             lambda s: s.get("settings", {}).get("Bluetooth") is False and s.get("settings", {}).get("Wi-Fi") is True,
             start=["System Settings"]),
    Scenario("send-email", ["Email sam@example.com, subject lunch, saying I'll be ten minutes late."],
             lambda s: any("sam@example.com" in m.get("to", "") and "late" in m.get("body", "").lower()
                           for m in s.get("mail", {}).get("sent", [])),
             start=["Mail"], needs_confirm=True, timeout_s=90),
    Scenario("delete-note", ["Delete the dentist note."],
             lambda s: not any("dentist" in n for n in notes(s)) and "notes" in s, start=["Notes"], needs_confirm=True),
    Scenario("search-open-result", ["Search for best hikes in Tasmania and open the Wikipedia result."],
             lambda s: s.get("browser", {}).get("page") == "Wikipedia" and "tasmania" in s.get("browser", {}).get("query", "").lower(),
             start=["Notes"], timeout_s=90),
    Scenario("redirect", ["Search for flights to Bali."],
             lambda s: "tokyo" in s.get("browser", {}).get("query", "").lower(), start=["Notes"],
             later=[(1.2, ["Actually, make that Tokyo."])]),
    Scenario("side-talk", ["Yeah I'll be there in five minutes, just finishing something."],
             lambda s: set(s) <= {"notes"} and len(notes(s)) == 3, start=["Notes"], timeout_s=20),
]
BY_NAME = {s.name: s for s in SCENARIOS}
