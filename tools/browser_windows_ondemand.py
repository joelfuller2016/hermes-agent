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
# Guards SESSIONS only: Chrome is never launched or polled while it is held.
LOCK = threading.RLock()
# Backend cache key -> {"done": Event set once the start finished, "url": CDP
# endpoint once ready, "profile": user-data-dir, "error": a failed start's
# exception, "uses": calls still using the browser, "last_use": monotonic
# time}. An entry without "url" is still starting.
SESSIONS = {}
REAPER_STARTED = False
START_TIMEOUT_SEC = 13.0
POLL_SEC = 0.2
PROBE_SEC = 1.5


def _version(folder_name):
    """Numeric version of a chromium-1259 or chrome-131.0.6778.85 folder name."""
    return tuple(int(n) for n in re.findall(r"\d+", folder_name.partition("-")[2]))


def _binary():
    """Newest build by version number: agent-browser first, then Playwright."""
    root = Path.home() / ".agent-browser" / "browsers"
    options = list(root.glob("chrome-*/chrome.exe")) if root.is_dir() else []
    if options:
        return max(options, key=lambda p: _version(p.parent.name))
    root = Path.home() / "AppData" / "Local" / "ms-playwright"
    options = list(root.glob("chromium-*/chrome-win64/chrome.exe"))
    if options:
        return max(options, key=lambda p: _version(p.parent.parent.name))
    raise RuntimeError("Chrome for Testing / Playwright Chromium is not installed")


def _owner(profile):
    """Find Chrome's browser process for our own ephemeral user-data-dir.

    Its renderer, GPU, utility and crashpad children carry the same
    --user-data-dir but also a --type= argument; the browser process has none.
    """
    import psutil
    target = str(profile).replace("/", "\\").casefold()
    for p in psutil.process_iter(["name", "cmdline"]):
        try:
            if (p.info.get("name") or "").casefold() != "chrome.exe":
                continue
            args = [arg.strip('"').replace("/", "\\").casefold() for arg in p.info.get("cmdline") or []]
            if any(arg.startswith("--type=") for arg in args):
                continue
            if any(arg.startswith("--user-data-dir=") and arg.split("=", 1)[1].strip('"') == target
                   for arg in args):
                return p
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return None


def _responds(url, timeout=PROBE_SEC):
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/json/version", timeout=timeout) as r:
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


def _idle_timeout():
    """browser.inactivity_timeout, through the browser tool's own resolver."""
    from tools.browser_tool import _get_session_inactivity_timeout
    return _get_session_inactivity_timeout()


def _reap_idle(now, idle_sec):
    """Pop and return idle sessions. A start still in progress, or a browser a
    call is still using, is never idle."""
    with LOCK:
        idle = [k for k, e in SESSIONS.items()
                if e["url"] and not e["uses"] and now - e["last_use"] >= idle_sec]
        return [(k, SESSIONS.pop(k)) for k in idle]


def _reap():
    while True:
        time.sleep(20)
        try:
            for name, entry in _reap_idle(time.monotonic(), _idle_timeout()):
                LOG.info("Closing idle, isolated Hermes Chrome for %s", name)
                _close(entry)
        except Exception:
            LOG.debug("Isolated Chrome idle cleanup failed", exc_info=True)


def _shutdown():
    with LOCK:
        entries = list(SESSIONS.values())
        SESSIONS.clear()
    for item in entries:
        # A start still in progress notices it was dropped at its next poll.
        # Wait for it, then close here: interpreter exit may stop its thread.
        item["done"].wait(timeout=5)
        if item["profile"] is not None:
            _close(item)


atexit.register(_shutdown)


def _registered(key, entry):
    with LOCK:
        return SESSIONS.get(key) is entry


def _discard(folder, process):
    """After a failed start: stop its Chrome, remove its folder. Never raises."""
    if process is not None:
        try:
            _close({"profile": folder / "profile"})
        except Exception:
            LOG.debug("Could not stop a failed isolated Chrome start", exc_info=True)
        try:
            if process.poll() is None:
                process.kill()
        except OSError:
            pass
    shutil.rmtree(folder, ignore_errors=True)


def _start(key, entry):
    """Launch and poll Chrome for an entry registered as starting, outside LOCK."""
    global REAPER_STARTED
    folder = process = None
    try:
        from tools.browser_tool import _build_browser_env
        from tools.browser_tool_cloud import _is_headed_mode
        binary = _binary()  # before anything is created on disk
        folder = Path(tempfile.mkdtemp(prefix="hermes-browser-ondemand-"))
        profile = folder / "profile"
        with LOCK:
            entry["profile"] = profile  # lets shutdown clean up a start it drops
            if SESSIONS.get(key) is not entry:
                raise RuntimeError("Isolated Chrome start was cancelled")
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as reserved:
            reserved.bind(("127.0.0.1", 0))
            port = reserved.getsockname()[1]
        cmd = [str(binary), *([] if _is_headed_mode() else ["--headless=new"]),
               "--remote-debugging-address=127.0.0.1",
               "--remote-debugging-port=" + str(port), "--no-first-run",
               "--no-default-browser-check", "--user-data-dir=" + str(profile),
               "about:blank"]
        # Same credential-scrubbed env as the other local browser launches.
        process = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, env=_build_browser_env(),
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        # Chrome auto-de-elevates on Windows. Its original launcher can exit 0
        # before the unelevated child binds a fixed loopback debugging port: don't trust poll().
        candidate = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + START_TIMEOUT_SEC
        while True:
            time.sleep(max(0.0, min(POLL_SEC, deadline - time.monotonic())))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError(
                    f"Chrome CDP did not start within {START_TIMEOUT_SEC:g} seconds; "
                    f"launcher exit={process.poll()}"
                )
            if _responds(candidate, timeout=min(PROBE_SEC, remaining)):
                break
            if not _registered(key, entry):
                raise RuntimeError("Isolated Chrome start was cancelled")
        with LOCK:
            if SESSIONS.get(key) is not entry:
                raise RuntimeError("Isolated Chrome start was cancelled")
            entry["url"] = candidate
            entry["uses"] = 1
            entry["last_use"] = time.monotonic()
            if not REAPER_STARTED:
                threading.Thread(target=_reap, name="hermes-chrome-idle-cleaner",
                                 daemon=True).start()
                REAPER_STARTED = True
    except BaseException as exc:
        with LOCK:
            if SESSIONS.get(key) is entry:
                del SESSIONS[key]
            entry["error"] = exc
        entry["done"].set()  # waiters get the error now; cleanup can be slow
        if folder is not None:
            _discard(folder, process)
        raise
    entry["done"].set()
    LOG.info("On-demand isolated Hermes Chrome ready for task %s", key)
    return candidate


def get_cdp_url(task_key: str) -> str:
    """Return a working local CDP endpoint; launch Chrome only on demand.

    A second caller for the same task waits for the start already in progress;
    callers for other tasks never wait on it. Each returned endpoint counts as
    one use until release(task_key, url): the idle reaper skips a browser in use.
    """
    key = task_key or "default"  # the backend cache key as given: distinct ids stay distinct
    while True:
        with LOCK:
            entry = SESSIONS.get(key)
            if entry is None:
                entry = SESSIONS[key] = {"done": threading.Event(), "url": None,
                                         "profile": None, "error": None, "uses": 0,
                                         "last_use": time.monotonic()}
                break
        if not entry["done"].is_set():
            entry["done"].wait()
            if entry["error"] is not None:
                raise RuntimeError(
                    f"Isolated Chrome start for task {key} failed: {entry['error']}"
                ) from entry["error"]
            continue
        if _responds(entry["url"]):
            with LOCK:
                if SESSIONS.get(key) is entry:
                    entry["uses"] += 1
                    entry["last_use"] = time.monotonic()
                    return entry["url"]
            continue
        with LOCK:
            stale = SESSIONS.pop(key) if SESSIONS.get(key) is entry else None
        if stale is not None:
            _close(stale)
    return _start(key, entry)


def release(task_key: str, url: str) -> None:
    """End one use of the endpoint get_cdp_url returned; idle time starts now."""
    with LOCK:
        entry = SESSIONS.get(task_key or "default")
        if entry is not None and entry["url"] == url and entry["uses"] > 0:
            entry["uses"] -= 1
            entry["last_use"] = time.monotonic()
