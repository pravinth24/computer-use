"""A simulated Mac desktop on Linux: Xvfb, a window manager, and the fixture
apps as browser windows. `open_app` is what `open "X"` does on the Mac."""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time

DISPLAY = os.environ.get("SIM_DISPLAY", ":99")
W, H = 1440, 900
BASE = "http://127.0.0.1:8800"
CHROME = os.environ.get("SIM_CHROME", "/opt/pw-browsers/chromium-1243/chrome-linux64/chrome")

# App name -> (window title, URL). The browser is a normal window with an address bar.
APPS = {
    "notes": ("Notes", f"{BASE}/notes.html"),
    "mail": ("Mail", f"{BASE}/mail.html"),
    "music": ("Music", f"{BASE}/music.html"),
    "spotify": ("Music", f"{BASE}/music.html"),
    "system settings": ("System Settings", f"{BASE}/settings.html"),
    "settings": ("System Settings", f"{BASE}/settings.html"),
}
BROWSERS = {"safari", "google chrome", "chrome", "browser", "firefox", "arc"}

ENV = dict(os.environ, DISPLAY=DISPLAY)
_procs: list[subprocess.Popen] = []
_profile = tempfile.mkdtemp(prefix="sim-chrome-")


def sh(*args: str, check: bool = False) -> str:
    r = subprocess.run(args, env=ENV, capture_output=True, text=True)
    if check and r.returncode:
        raise RuntimeError(f"{args[0]} failed: {r.stderr.strip()}")
    return r.stdout.strip()


def start() -> None:
    _procs.append(subprocess.Popen(["Xvfb", DISPLAY, "-screen", "0", f"{W}x{H}x24", "-nolisten", "tcp"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    time.sleep(0.8)
    _procs.append(subprocess.Popen(["openbox"], env=ENV, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    subprocess.run(["xsetroot", "-solid", "#3a6ea5"], env=ENV, capture_output=True) if shutil.which("xsetroot") else None
    time.sleep(0.4)


def stop() -> None:
    for p in reversed(_procs):
        p.terminate()
    for p in _procs:
        try:
            p.wait(3)
        except Exception:
            p.kill()
    _procs.clear()
    shutil.rmtree(_profile, ignore_errors=True)


def _chrome(*args: str) -> None:
    flags = [CHROME, f"--user-data-dir={_profile}", "--no-first-run", "--no-default-browser-check",
             "--no-proxy-server", "--disable-features=Translate,MediaRouter", "--password-store=basic",
             "--disable-gpu", "--no-sandbox", "--test-type", f"--window-size={W},{H - 30}", "--window-position=0,0"]
    _procs.append(subprocess.Popen(flags + list(args), env=ENV, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))


def windows() -> list[tuple[str, str]]:
    """(id, title) of every top-level window."""
    out = []
    for line in sh("wmctrl", "-l").splitlines():
        parts = line.split(None, 3)
        if len(parts) == 4:
            out.append((parts[0], parts[3]))
    return out


def front() -> str | None:
    wid = sh("xdotool", "getactivewindow")
    if not wid:
        return None
    title = sh("xdotool", "getwindowname", wid)
    for name, (t, _) in APPS.items():
        if title.startswith(t):
            return t
    if " - Search" in title or title in ("Search", "New Tab") or title.endswith(" - Wikipedia") or " - " in title:
        return "Safari"
    return title or None


def _wait_title(prefix: str, timeout: float = 8.0) -> str | None:
    end = time.time() + timeout
    while time.time() < end:
        for wid, title in windows():
            if title.startswith(prefix) or (prefix == "*browser*" and ("Search" in title or " - " in title)):
                return wid
        time.sleep(0.1)
    return None


def open_app(name: str) -> str | None:
    """Bring the app to the front, launching it if needed. Returns an error or None."""
    key = name.strip().strip('"').lower().removesuffix(".app")
    if key in BROWSERS:
        wid = _wait_title("*browser*", timeout=0)
        if not wid:
            _chrome(f"{BASE}/search")
            wid = _wait_title("*browser*")
        if wid:
            sh("wmctrl", "-ia", wid)
            return None
        return "browser did not start"
    if key not in APPS:
        return f"no app named {name!r}"
    title, url = APPS[key]
    wid = _wait_title(title, timeout=0)
    if not wid:
        _chrome(f"--app={url}")
        wid = _wait_title(title)
    if not wid:
        return f"{title} did not start"
    sh("wmctrl", "-ia", wid)
    return None


def open_url(url: str) -> None:
    _chrome(url)


def close_all() -> None:
    for wid, _ in windows():
        sh("wmctrl", "-ic", wid)
    time.sleep(0.5)
