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
from urllib.parse import urlsplit
import urllib.request

from hermes_constants import hermes_home_key

LOG = logging.getLogger(__name__)
# Guards SESSIONS only: Chrome is never launched or polled while it is held.
LOCK = threading.RLock()
# (hermes_home_key(), backend cache key) -> {"done": Event set once the start
# finished, "url": CDP endpoint once ready, "profile": user-data-dir, "error": a
# failed start's exception, "uses": calls still using the browser,
# "supervisors": task ids of the CDP supervisors attached to it, "last_use":
# monotonic time}. An entry without "url" is still starting.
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

    Names are read first and command lines only for chrome.exe: much cheaper,
    and other processes' access errors never come up. Its renderer, GPU,
    utility and crashpad children carry the same --user-data-dir but also a
    --type= argument; the browser process has none.
    """
    import psutil
    target = str(profile).replace("/", "\\").casefold()
    for p in psutil.process_iter(["name"]):
        try:
            if (p.info.get("name") or "").casefold() != "chrome.exe":
                continue
            args = [arg.strip('"').replace("/", "\\").casefold() for arg in p.cmdline() or []]
            if any(arg.startswith("--type=") for arg in args):
                continue
            if any(arg.startswith("--user-data-dir=") and arg.split("=", 1)[1].strip('"') == target
                   for arg in args):
                return p
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return None


# The endpoint is always our own 127.0.0.1 port: never send the probe through an HTTP proxy.
_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _responds(url, timeout=PROBE_SEC):
    try:
        with _DIRECT.open(url.rstrip("/") + "/json/version", timeout=timeout) as r:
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


def _same_endpoint(a, b):
    """Same host and port: a supervisor holds the resolved ws:// form of our http:// endpoint."""
    try:
        a, b = urlsplit(a or ""), urlsplit(b or "")
        return a.port is not None and (a.hostname, a.port) == (b.hostname, b.port)
    except ValueError:
        return False


def _stop_supervisors(entry):
    """Stop the CDP supervisors browser_exec attached to this browser, the way
    browser_tool's cleanup does, before Chrome goes away. A supervisor its task
    has since attached to another browser keeps running."""
    if not entry.get("supervisors"):
        return
    from tools.browser_supervisor import SUPERVISOR_REGISTRY
    for task_id in sorted(entry["supervisors"]):
        supervisor = SUPERVISOR_REGISTRY.get(task_id)
        if supervisor is not None and _same_endpoint(supervisor.cdp_url, entry["url"]):
            SUPERVISOR_REGISTRY.stop(task_id)


def _end(name, entry):
    """Stop the browser's supervisors, then close it. Best effort; never raises."""
    for step in (_stop_supervisors, _close):
        try:
            step(entry)
        except Exception:
            LOG.warning("Isolated Chrome cleanup (%s) failed for %s", step.__name__, name, exc_info=True)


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


def _reap_once(now):
    """One idle sweep. A browser that fails to close never stops the rest."""
    for name, entry in _reap_idle(now, _idle_timeout()):
        LOG.info("Closing idle, isolated Hermes Chrome for %s", name)
        _end(name, entry)


def _reap():
    while True:
        time.sleep(20)
        try:
            _reap_once(time.monotonic())
        except Exception:
            LOG.debug("Isolated Chrome idle sweep failed", exc_info=True)


def _session_key(task_key):
    """Session identity: the owning Hermes profile plus the backend cache key as
    given, so distinct ids stay distinct and profiles never share a browser."""
    return (hermes_home_key(), task_key or "default")


def close_sessions(task_key=None):
    """Close this profile's on-demand Chrome for ``task_key``, or every one (all
    profiles) when it is None, unless a call still uses it. Called by browser_tool's
    cleanup_browser() and cleanup_all_browsers(); per-turn cleanup already skips
    those in headed mode."""
    with LOCK:
        keys = list(SESSIONS) if task_key is None else [_session_key(task_key)]
        closing = [(k, SESSIONS.pop(k)) for k in keys
                   if k in SESSIONS and SESSIONS[k]["url"] and not SESSIONS[k]["uses"]]
    for name, entry in closing:
        _end(name, entry)


def _shutdown():
    with LOCK:
        entries = list(SESSIONS.items())
        SESSIONS.clear()
    for name, item in entries:
        # A start still in progress notices it was dropped at its next poll.
        # Wait for it, then close here: interpreter exit may stop its thread.
        item["done"].wait(timeout=5)
        if item["profile"] is not None:
            _end(name, item)


atexit.register(_shutdown)


def _registered(key, entry):
    with LOCK:
        return SESSIONS.get(key) is entry


def _add_use(entry, supervisor_task):
    """Count one more use of a ready entry (LOCK held)."""
    entry["uses"] += 1
    entry["last_use"] = time.monotonic()
    if supervisor_task:
        entry["supervisors"].add(supervisor_task)


def _answers_within(url, budget, keep_waiting):
    """Probe ``url`` until it answers (True), ``budget`` seconds pass or
    keep_waiting() turns false. Each pause and each probe is capped by the time left."""
    deadline = time.monotonic() + budget
    while True:
        time.sleep(max(0.0, min(POLL_SEC, deadline - time.monotonic())))
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not keep_waiting():
            return False
        if _responds(url, timeout=min(PROBE_SEC, remaining)):
            return True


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


def _start(key, entry, supervisor_task):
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
        if not _answers_within(candidate, START_TIMEOUT_SEC, lambda: _registered(key, entry)):
            if not _registered(key, entry):
                raise RuntimeError("Isolated Chrome start was cancelled")
            raise RuntimeError(
                f"Chrome CDP did not start within {START_TIMEOUT_SEC:g} seconds; "
                f"launcher exit={process.poll()}"
            )
        with LOCK:
            if SESSIONS.get(key) is not entry:
                raise RuntimeError("Isolated Chrome start was cancelled")
            entry["url"] = candidate
            _add_use(entry, supervisor_task)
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
    LOG.info("On-demand isolated Hermes Chrome ready for task %s", key[1])
    return candidate


def get_cdp_url(task_key: str, supervisor_task: str | None = None) -> str:
    """Return a working local CDP endpoint; launch Chrome only on demand.

    A second caller for the same task waits for the start already in progress;
    callers for other tasks never wait on it. Each returned endpoint counts as
    one use until release(task_key, url), and no cleanup closes a browser in
    use. ``supervisor_task`` is the task id of the CDP supervisor the caller
    attaches to this browser; closing the browser stops it first. Sessions
    belong to the calling Hermes profile: a named session is reused only there.
    """
    key = _session_key(task_key)
    name = key[1]
    while True:
        with LOCK:
            entry = SESSIONS.get(key)
            if entry is None:
                entry = SESSIONS[key] = {"done": threading.Event(), "url": None,
                                         "profile": None, "error": None, "uses": 0,
                                         "supervisors": set(), "last_use": time.monotonic()}
                break
        if not entry["done"].is_set():
            entry["done"].wait()
            if entry["error"] is not None:
                raise RuntimeError(
                    f"Isolated Chrome start for task {name} failed: {entry['error']}"
                ) from entry["error"]
            continue
        if not _responds(entry["url"]):
            with LOCK:
                registered = SESSIONS.get(key) is entry
                in_use = registered and entry["uses"] > 0
                if registered and not in_use:
                    del SESSIONS[key]
            if not registered:
                continue
            if not in_use:
                _end(key, entry)  # not answering and no call uses it: replace it
                continue
            # A call still uses this browser, so it is never closed here. A busy
            # Chrome gets the start budget to answer again; otherwise this call fails.
            if not _answers_within(entry["url"], START_TIMEOUT_SEC, lambda: _registered(key, entry)):
                if not _registered(key, entry):
                    continue
                raise RuntimeError(
                    f"Isolated Chrome for task {name} is in use by another call and did not "
                    f"answer within {START_TIMEOUT_SEC:g} seconds; try again"
                )
        with LOCK:
            if SESSIONS.get(key) is entry:
                _add_use(entry, supervisor_task)
                return entry["url"]
    return _start(key, entry, supervisor_task)


def release(task_key: str, url: str) -> None:
    """End one use of the endpoint get_cdp_url returned; idle time starts now."""
    with LOCK:
        entry = SESSIONS.get(_session_key(task_key))
        if entry is not None and entry["url"] == url and entry["uses"] > 0:
            entry["uses"] -= 1
            entry["last_use"] = time.monotonic()
