"""Lazy isolated Chrome CDP for elevated Windows Hermes browser sessions.
No service, no real-user browser profile, sandbox remains enabled.
"""
from __future__ import annotations
import atexit
import json
import logging
from pathlib import Path
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.request

LOG = logging.getLogger(__name__)
LOCK = threading.RLock()
SESSIONS = {}
REAPER_STARTED = False
IDLE_SEC = 300


def _binary():
    root = Path.home() / ".agent-browser" / "browsers"
    options = list(root.glob("chrome-*/chrome.exe")) if root.is_dir() else []
    if not options:
        root = Path.home() / "AppData" / "Local" / "ms-playwright"
        options = list(root.glob("chromium-*/chrome-win64/chrome.exe"))
    if not options:
        raise RuntimeError("Chrome for Testing / Playwright Chromium is not installed")
    return max(options, key=lambda p: p.parent.name)


def _owner(profile):
    """Find only Chrome's main process for our own ephemeral user-data-dir."""
    import psutil
    target = str(profile).replace("/", "\\").casefold()
    for p in psutil.process_iter(["name", "cmdline"]):
        try:
            if (p.info.get("name") or "").casefold() != "chrome.exe":
                continue
            for arg in p.info.get("cmdline") or []:
                normalized = arg.strip('"').replace("/", "\\").casefold()
                if normalized.startswith("--user-data-dir=") and normalized.split("=", 1)[1].strip('"') == target:
                    return p
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return None


def _responds(url):
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/json/version", timeout=1.5) as r:
            return r.status == 200 and bool(json.load(r).get("webSocketDebuggerUrl"))
    except (OSError, ValueError, TimeoutError):
        return False


def _close(info):
    import psutil
    owner = _owner(info["profile"])
    if owner:
        try:
            children = owner.children(recursive=True)
            for p in children + [owner]:
                try:
                    p.terminate()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            _, alive = psutil.wait_procs(children + [owner], timeout=2)
            for p in alive:
                try:
                    p.kill()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    if not _owner(info["profile"]):
        shutil.rmtree(info["profile"].parent, ignore_errors=True)


def _reap():
    while True:
        time.sleep(20)
        with LOCK:
            now = time.monotonic()
            old = [(k, SESSIONS.pop(k)) for k in list(SESSIONS)
                   if now - SESSIONS[k]["last_use"] >= IDLE_SEC]
        for name, entry in old:
            LOG.info("Closing idle, isolated Hermes Chrome for %s", name)
            _close(entry)


def _shutdown():
    with LOCK:
        entries = list(SESSIONS.values())
        SESSIONS.clear()
    for item in entries:
        _close(item)


atexit.register(_shutdown)


def get_cdp_url(task_key: str) -> str:
    """Return a working local CDP endpoint; launch Chrome only on demand."""
    global REAPER_STARTED
    key = re.sub(r"[^A-Za-z0-9_-]", "_", task_key or "default")[:75]
    with LOCK:
        previous = SESSIONS.get(key)
        if previous and _responds(previous["url"]):
            previous["last_use"] = time.monotonic()
            return previous["url"]
        if previous:
            _close(previous)
            del SESSIONS[key]
        folder = Path(tempfile.mkdtemp(prefix="hermes-browser-ondemand-"))
        profile = folder / "profile"
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as reserved:
            reserved.bind(("127.0.0.1", 0))
            port = reserved.getsockname()[1]
        cmd = [str(_binary()), "--headless=new",
               "--remote-debugging-address=127.0.0.1",
               "--remote-debugging-port=" + str(port), "--no-first-run",
               "--no-default-browser-check", "--user-data-dir=" + str(profile),
               "about:blank"]
        process = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        # Chrome auto-de-elevates on Windows. Its original launcher can exit 0
        # before the unelevated child binds a fixed loopback debugging port: don't trust poll().
        endpoint = None
        candidate = f"http://127.0.0.1:{port}"
        for _ in range(65):
            time.sleep(0.2)
            if _responds(candidate):
                endpoint = candidate
                break
        if not endpoint:
            _close({"profile": profile})
            raise RuntimeError(
                f"Chrome CDP did not start within 13 seconds; launcher exit={process.poll()}"
            )
        SESSIONS[key] = {"profile": profile, "url": endpoint,
                         "last_use": time.monotonic()}
        if not REAPER_STARTED:
            threading.Thread(target=_reap, name="hermes-chrome-idle-cleaner",
                             daemon=True).start()
            REAPER_STARTED = True
        LOG.info("On-demand isolated Hermes Chrome ready for task %s", key)
        return endpoint
