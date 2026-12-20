"""On-demand isolated Chrome for elevated Windows sessions (tools/browser_windows_ondemand.py).

No real Chrome runs: Popen is faked, the CDP probe asks the fake, and the
process scan finds nothing.
"""

import threading
import time
from pathlib import Path

import pytest

from tools import browser_windows_ondemand as ondemand

# A Chrome launched from a thread with this name does not answer CDP until the
# test releases it.
HELD = "held-start"


class _FakeChrome:
    """Popen stand-in; its CDP port answers once ``ready`` is set."""

    def __init__(self, cmd):
        port_arg = next(a for a in cmd if a.startswith("--remote-debugging-port="))
        self.port = int(port_arg.split("=", 1)[1])
        self.ready = threading.Event()

    def poll(self):
        return None

    def kill(self):
        pass


class _Browsers:
    def __init__(self, temp_root):
        self.temp_root = temp_root
        self.launched = []
        self._lock = threading.Lock()

    def popen(self, cmd, **_kwargs):
        chrome = _FakeChrome(cmd)
        if threading.current_thread().name != HELD:
            chrome.ready.set()
        with self._lock:
            self.launched.append(chrome)
        return chrome

    def responds(self, url):
        port = int(url.rsplit(":", 1)[1])
        with self._lock:
            return any(c.port == port and c.ready.is_set() for c in self.launched)

    def release(self):
        with self._lock:
            for chrome in self.launched:
                chrome.ready.set()

    def folders(self):
        return sorted(self.temp_root.glob("hermes-browser-ondemand-*"))


@pytest.fixture
def browsers(monkeypatch, tmp_path):
    home = tmp_path / "home"
    exe = home / "AppData" / "Local" / "ms-playwright" / "chromium-1259" / "chrome-win64" / "chrome.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    temp_root = tmp_path / "temp"
    temp_root.mkdir()
    fake = _Browsers(temp_root)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(ondemand.tempfile, "tempdir", str(temp_root))
    monkeypatch.setattr(ondemand.subprocess, "Popen", fake.popen)
    monkeypatch.setattr(ondemand, "_responds", fake.responds)
    monkeypatch.setattr(ondemand, "_owner", lambda _profile: None)  # no process scan
    monkeypatch.setattr(ondemand, "SESSIONS", {})
    monkeypatch.setattr(ondemand, "REAPER_STARTED", True)  # no idle-reaper thread
    yield fake
    fake.release()


def _in_thread(name, fn):
    out = {}

    def run():
        try:
            out["url"] = fn()
        except Exception as exc:
            out["error"] = exc

    thread = threading.Thread(target=run, name=name, daemon=True)
    thread.start()
    return thread, out


def _wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


def _raise(exc):
    def fail(*_args, **_kwargs):
        raise exc

    return fail


def test_slow_start_does_not_block_other_tasks(browsers):
    held, held_out = _in_thread(HELD, lambda: ondemand.get_cdp_url("task-a"))
    try:
        assert _wait_until(lambda: len(browsers.launched) == 1)  # task-a's Chrome is not answering yet

        url_b = ondemand.get_cdp_url("task-b")

        assert held.is_alive() and not held_out, "task-b waited for task-a's start"
    finally:
        browsers.release()
        held.join(timeout=10)
    assert held_out["url"] != url_b
    assert len(browsers.launched) == 2


def test_second_caller_for_the_same_task_waits_for_the_start_in_progress(browsers):
    held, held_out = _in_thread(HELD, lambda: ondemand.get_cdp_url("task"))
    waiter = None
    try:
        assert _wait_until(lambda: len(browsers.launched) == 1)
        entered = threading.Event()

        def second_call():
            entered.set()
            return ondemand.get_cdp_url("task")

        waiter, waiter_out = _in_thread("waiter", second_call)
        assert entered.wait(timeout=5)
        # Give it time to reach the wait; arriving later only reuses the result.
        time.sleep(0.2)

        assert waiter.is_alive() and not waiter_out
    finally:
        browsers.release()
        held.join(timeout=10)
        if waiter is not None:
            waiter.join(timeout=10)
    assert waiter_out["url"] == held_out["url"]
    assert len(browsers.launched) == 1


def test_idle_reaper_and_shutdown_handle_a_start_in_progress(browsers):
    ondemand.get_cdp_url("ready-task")
    held, held_out = _in_thread(HELD, lambda: ondemand.get_cdp_url("starting-task"))
    try:
        assert _wait_until(lambda: len(browsers.launched) == 2)

        reaped = ondemand._reap_idle(time.monotonic() + 10 * ondemand.IDLE_SEC)
        for _name, entry in reaped:
            ondemand._close(entry)

        assert [name for name, _entry in reaped] == ["ready-task"]
        assert "starting-task" in ondemand.SESSIONS

        ondemand._shutdown()  # atexit

        assert ondemand.SESSIONS == {}
    finally:
        browsers.release()
        held.join(timeout=10)
    assert "cancelled" in str(held_out.get("error"))
    assert browsers.folders() == []


def test_missing_chrome_creates_no_temp_folder(browsers, monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "no-browsers")

    with pytest.raises(RuntimeError, match="not installed"):
        ondemand.get_cdp_url("task")

    assert browsers.folders() == []
    assert ondemand.SESSIONS == {}


@pytest.mark.parametrize("failure", ["launch", "cdp-timeout"])
def test_failed_start_removes_its_temp_folder_and_keeps_its_error(browsers, monkeypatch, failure):
    # A cleanup step that fails too must not replace the start's own error.
    monkeypatch.setattr(ondemand, "_owner", _raise(RuntimeError("process scan failed")))
    if failure == "launch":
        monkeypatch.setattr(ondemand.subprocess, "Popen", _raise(OSError("launch refused")))
        expected, message = OSError, "launch refused"
    else:
        monkeypatch.setattr(ondemand, "START_POLLS", 3)
        monkeypatch.setattr(ondemand, "POLL_SEC", 0.01)
        monkeypatch.setattr(ondemand, "_responds", lambda _url: False)
        expected, message = RuntimeError, "did not start"

    with pytest.raises(expected, match=message):
        ondemand.get_cdp_url("task")

    assert browsers.folders() == []
    assert ondemand.SESSIONS == {}


@pytest.mark.parametrize(
    ("layout", "builds", "newest"),
    [
        pytest.param(
            ".agent-browser/browsers/{}/chrome.exe",
            ["chrome-99.0.4844.51", "chrome-131.0.6778.9", "chrome-131.0.6778.85"],
            "chrome-131.0.6778.85",
            id="agent-browser",
        ),
        pytest.param(
            "AppData/Local/ms-playwright/{}/chrome-win64/chrome.exe",
            ["chromium-999", "chromium-1217", "chromium-1259"],
            "chromium-1259",
            id="playwright",
        ),
    ],
)
def test_binary_picks_the_newest_build_by_version_number(monkeypatch, tmp_path, layout, builds, newest):
    for build in builds:
        exe = tmp_path / layout.format(build)
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    assert newest in ondemand._binary().parts
