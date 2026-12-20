"""On-demand isolated Chrome for elevated Windows sessions (tools/browser_windows_ondemand.py).

No real Chrome runs: Popen is faked, the CDP probe asks the fake, and the
process scan finds nothing.
"""

import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from tools import browser_supervisor
from tools import browser_tool_cdp as bt_cdp
from tools import browser_tool_cloud as bt_cloud
from tools import browser_windows_ondemand as ondemand
from tools.browser_tool_lifecycle import cleanup_all_browsers, cleanup_browser

# A Chrome launched from a thread with this name does not answer CDP until the
# test releases it.
HELD = "held-start"
LATER = 10_000  # seconds: far past any idle timeout


class _FakeChrome:
    """Popen stand-in; its CDP port answers once ``ready`` is set."""

    def __init__(self, cmd, kwargs):
        self.cmd = cmd
        self.kwargs = kwargs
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

    def popen(self, cmd, **kwargs):
        chrome = _FakeChrome(cmd, kwargs)
        if threading.current_thread().name != HELD:
            chrome.ready.set()
        with self._lock:
            self.launched.append(chrome)
        return chrome

    def responds(self, url, timeout=None):
        port = int(url.rsplit(":", 1)[1])
        with self._lock:
            return any(c.port == port and c.ready.is_set() for c in self.launched)

    def release(self):
        with self._lock:
            for chrome in self.launched:
                chrome.ready.set()

    def folders(self):
        return sorted(self.temp_root.glob("hermes-browser-ondemand-*"))


class _FakeRegistry:
    """SUPERVISOR_REGISTRY stand-in: no WebSocket, records attach and stop in order."""

    def __init__(self, events):
        self.by_task = {}
        self.events = events

    def get_or_start(self, task_id, cdp_url, **_kwargs):
        self.by_task[task_id] = SimpleNamespace(cdp_url=cdp_url)
        self.events.append(("attach", task_id))

    def get(self, task_id):
        return self.by_task.get(task_id)

    def stop(self, task_id):
        if self.by_task.pop(task_id, None) is not None:
            self.events.append(("stop", task_id))

    def stop_all(self):
        for task_id in list(self.by_task):
            self.stop(task_id)


def _ws(url):
    """The resolved WebSocket form a supervisor holds for an http:// endpoint."""
    return url.replace("http://", "ws://") + "/devtools/browser/test"


@pytest.fixture
def browsers(monkeypatch, tmp_path):
    home = tmp_path / "home"
    exe = home / "AppData" / "Local" / "ms-playwright" / "chromium-1259" / "chrome-win64" / "chrome.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    temp_root = tmp_path / "temp"
    temp_root.mkdir()
    fake = _Browsers(temp_root)
    fake.events = []
    fake.registry = _FakeRegistry(fake.events)
    monkeypatch.setattr(browser_supervisor, "SUPERVISOR_REGISTRY", fake.registry)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(ondemand.tempfile, "tempdir", str(temp_root))
    monkeypatch.setattr(ondemand.subprocess, "Popen", fake.popen)
    monkeypatch.setattr(ondemand, "_responds", fake.responds)
    monkeypatch.setattr(ondemand, "_owner", lambda _profile: None)  # no process scan
    monkeypatch.setattr(ondemand, "SESSIONS", {})
    monkeypatch.setattr(ondemand, "REAPER_STARTED", True)  # no idle-reaper thread
    monkeypatch.setattr(bt_cloud, "_is_headed_mode", lambda: False)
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
    ready_url = ondemand.get_cdp_url("ready-task")
    ondemand.release("ready-task", ready_url)
    held, held_out = _in_thread(HELD, lambda: ondemand.get_cdp_url("starting-task"))
    try:
        assert _wait_until(lambda: len(browsers.launched) == 2)

        reaped = ondemand._reap_idle(time.monotonic() + LATER, 120)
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


def test_reaper_skips_a_browser_in_use_until_it_is_released(browsers):
    url = ondemand.get_cdp_url("task")
    assert ondemand.get_cdp_url("task") == url  # a second call: two uses

    ondemand.release("task", url)
    assert ondemand._reap_idle(time.monotonic() + LATER, 120) == []  # one call still uses it

    ondemand.release("task", url)
    reaped = ondemand._reap_idle(time.monotonic() + LATER, 120)
    for _name, entry in reaped:
        ondemand._close(entry)

    assert [name for name, _entry in reaped] == ["task"]
    assert browsers.folders() == []


def test_failed_probe_never_closes_a_browser_another_call_is_using(browsers, monkeypatch):
    url = ondemand.get_cdp_url("task")  # a running browser_exec still holds this use
    answers = iter([False, False, True])  # busy: misses two probes, then answers
    monkeypatch.setattr(ondemand, "_responds", lambda _url, timeout=None: next(answers, True))

    assert ondemand.get_cdp_url("task") == url

    monkeypatch.setattr(ondemand, "_responds", lambda _url, timeout=None: False)  # stops answering
    monkeypatch.setattr(ondemand, "START_TIMEOUT_SEC", 0.3)
    with pytest.raises(RuntimeError, match="in use by another call"):
        ondemand.get_cdp_url("task")

    assert ondemand.SESSIONS["task"]["url"] == url
    assert len(browsers.launched) == 1
    assert len(browsers.folders()) == 1  # never closed


def test_cleanup_browser_closes_the_tasks_ondemand_chrome_unless_in_use(browsers):
    for task_id in ("task-1", "task-2"):
        ondemand.release(task_id, ondemand.get_cdp_url(task_id))
    ondemand.get_cdp_url("task-3")  # a browser_exec still running

    for task_id in ("task-1", "task-3"):
        cleanup_browser(task_id)

    assert sorted(ondemand.SESSIONS) == ["task-2", "task-3"]
    assert len(browsers.folders()) == 2


def test_cleanup_all_browsers_closes_every_ondemand_chrome_not_in_use(browsers):
    ondemand.release("idle-task", ondemand.get_cdp_url("idle-task"))
    ondemand.get_cdp_url("busy-task")

    cleanup_all_browsers()

    assert list(ondemand.SESSIONS) == ["busy-task"]
    assert len(browsers.folders()) == 1


def test_reaper_stops_each_browsers_supervisor_first_and_survives_a_failed_close(browsers, monkeypatch):
    url_a = ondemand.get_cdp_url("task-a", supervisor_task="sup-a")
    url_b = ondemand.get_cdp_url("task-b", supervisor_task="sup-b")
    ondemand.release("task-a", url_a)
    ondemand.release("task-b", url_b)
    browsers.registry.get_or_start("sup-a", _ws(url_a))  # still on task-a's browser
    browsers.registry.get_or_start("sup-b", "ws://127.0.0.1:9/devtools/browser/other")  # moved on since
    browsers.events.clear()
    real_close = ondemand._close

    def close(entry):
        browsers.events.append(("close", entry["url"]))
        if entry["url"] == url_a:
            raise RuntimeError("process scan failed")
        real_close(entry)

    monkeypatch.setattr(ondemand, "_close", close)

    ondemand._reap_once(time.monotonic() + LATER)

    assert browsers.events == [("stop", "sup-a"), ("close", url_a), ("close", url_b)]
    assert ondemand.SESSIONS == {}
    assert browsers.registry.get("sup-b") is not None


def test_idle_timeout_is_the_configured_browser_inactivity_timeout(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("BROWSER_INACTIVITY_TIMEOUT", raising=False)
    (tmp_path / "config.yaml").write_text("browser:\n  inactivity_timeout: 900\n", encoding="utf-8")

    assert ondemand._idle_timeout() == 900


def test_distinct_task_ids_get_distinct_browsers(browsers):
    long_id = "x" * 80
    task_ids = ["test.a", "test_a", long_id + "-one", long_id + "-two"]

    urls = [ondemand.get_cdp_url(task_id) for task_id in task_ids]

    assert len(set(urls)) == len(task_ids)
    assert len(browsers.launched) == len(task_ids)


def test_chrome_gets_the_credential_scrubbed_browser_env(browsers, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-a-real-key")

    ondemand.get_cdp_url("task")

    env = browsers.launched[0].kwargs.get("env")
    assert env is not None, "Chrome inherited the whole Hermes environment"
    assert "OPENAI_API_KEY" not in env
    assert "PATH" in {key.upper() for key in env}


@pytest.mark.parametrize("headed", [False, True])
def test_headless_flag_follows_headed_mode(browsers, monkeypatch, headed):
    monkeypatch.setattr(bt_cloud, "_is_headed_mode", lambda: headed)

    ondemand.get_cdp_url("task")

    assert ("--headless=new" in browsers.launched[0].cmd) is (not headed)


def test_start_timeout_counts_the_probes_too(browsers, monkeypatch):
    def slow_probe(_url, timeout=5.0):
        time.sleep(timeout)  # a probe that hangs for as long as it is allowed to
        return False

    monkeypatch.setattr(ondemand, "START_TIMEOUT_SEC", 0.5)
    monkeypatch.setattr(ondemand, "PROBE_SEC", 5.0)
    monkeypatch.setattr(ondemand, "_responds", slow_probe)
    started = time.monotonic()

    with pytest.raises(RuntimeError, match=r"did not start within 0\.5 seconds"):
        ondemand.get_cdp_url("task")

    assert time.monotonic() - started < 2.5


def test_owner_is_the_browser_process_not_one_of_its_children(monkeypatch, tmp_path):
    profile = tmp_path / "hermes-browser-ondemand-x" / "profile"
    data_dir = f"--user-data-dir={profile}"

    def chrome(*args):
        return SimpleNamespace(info={"name": "chrome.exe", "cmdline": ["chrome.exe", *args]})

    browser = chrome("--headless=new", data_dir, "about:blank")
    processes = [
        chrome("--type=utility", "--utility-sub-type=network.mojom.NetworkService", data_dir),
        chrome("--type=crashpad-handler", data_dir),
        chrome("--type=renderer", data_dir),
        chrome(f"--user-data-dir={tmp_path / 'other' / 'profile'}"),
        browser,
    ]
    monkeypatch.setattr(psutil, "process_iter", lambda _attrs=None: iter(processes))

    assert ondemand._owner(profile) is browser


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
        monkeypatch.setattr(ondemand, "START_TIMEOUT_SEC", 0.05)
        monkeypatch.setattr(ondemand, "_responds", lambda _url, timeout=None: False)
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


@pytest.mark.windows_only
def test_browser_exec_holds_its_ondemand_browser_until_the_cli_is_done(browsers, monkeypatch, tmp_path):
    import tools.browser_use_cli as bu_cli

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text("browser:\n  windows_ondemand_cdp: true\n", encoding="utf-8")
    monkeypatch.setattr(bt_cloud, "_get_cloud_provider", lambda: None)
    monkeypatch.setattr(bt_cdp, "_resolve_cdp_override", _ws)  # no /json/version fetch
    monkeypatch.setattr(bu_cli, "_find_cli", lambda: ["browser-use"])
    seen = {}

    def cli_times_out(cmd, _code, env, timeout):
        seen["env"] = dict(env)
        seen["idle_while_running"] = ondemand._reap_idle(time.monotonic() + LATER, 120)
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(bu_cli, "_run_cli_killing_process_group", cli_times_out)

    out = bu_cli.browser_exec("print(1)", task_id="task-1", timeout_s=30)

    assert "timed out" in out
    assert seen["idle_while_running"] == []
    assert seen["env"]["BU_CDP_URL"].startswith("http://127.0.0.1:")
    assert not [key for key in seen["env"] if key.startswith("_HERMES_BU_")]
    assert browsers.events == [("attach", "task-1")]

    ondemand._reap_once(time.monotonic() + LATER)  # idle now: the CLI call is done

    assert browsers.events == [("attach", "task-1"), ("stop", "task-1")]
    assert ondemand.SESSIONS == {}
    assert browsers.folders() == []
