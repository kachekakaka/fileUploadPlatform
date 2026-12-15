"""Cross-process coordination is independent of the deployment ID and the business database."""

from concurrent.futures import ThreadPoolExecutor
import multiprocessing
from pathlib import Path
import subprocess
from threading import Event
import time

import pytest

from upload_platform.domain.core import Problem, uid
from upload_platform.infrastructure.engine_isolation import EngineBusy, EngineIsolation
from upload_platform.infrastructure.windows import JobHost, ProcessNotStarted
from upload_platform.portable import _check_image
from helpers.engine_isolation import lock_engine_image

BUILDS = {"bilibili": "bue", "baidu": "bdu"}


def _report(instance):
    EngineIsolation(instance, BUILDS, None).busy("bdu", 33)


def _hold_probe(instance, entered):
    def check(_):
        entered.set()
        time.sleep(60)

    EngineIsolation(instance, BUILDS, check).probe("baidu", startup=True)


def test_old_start_cannot_erase_a_later_lock_and_abandoned_probe_can_be_reclaimed():
    ctx = multiprocessing.get_context("spawn")
    instance = uid()
    entered, release = Event(), Event()

    def slow(_):
        entered.set()
        assert release.wait(15)

    api = EngineIsolation(instance, BUILDS, slow)
    other = EngineIsolation(uid(), BUILDS, None)
    checks = []
    worker = EngineIsolation(instance, BUILDS, checks.append)
    api.busy("bdu", 32)
    with ThreadPoolExecutor(1) as pool:
        checking = pool.submit(api.probe, "baidu", startup=True)
        try:
            assert entered.wait(10)
            worker._states["baidu"].due = 0
            worker.probe("baidu")
            assert not checks
            proc = ctx.Process(target=_report, args=(instance,))
            proc.start()
            proc.join(10)
            assert proc.exitcode == 0
        finally:
            release.set()
        checking.result()
    assert api.paused() == worker.paused() == ("baidu",)
    assert "33" in worker.warning() and not other.paused()
    ready = ctx.Event()
    proc = ctx.Process(target=_hold_probe, args=(instance, ready))
    proc.start()
    try:
        assert ready.wait(10)
    finally:
        proc.terminate()
        proc.join(10)
    worker._states["baidu"].due = 0
    worker.probe("baidu")
    assert checks == ["baidu"] and not api.paused()


def test_coalesced_probe_backoff_and_worker_precedence():
    calls = []
    ready = Event()
    entered, release = Event(), Event()

    def check(platform):
        calls.append(platform)
        if not ready.is_set():
            raise EngineBusy(Path("engine.exe"), "capabilities", 258)
        entered.set()
        assert release.wait(10)

    instance = uid()
    worker = EngineIsolation(instance, BUILDS, check)
    seen = Event()

    def present():
        seen.set()
        return True

    api = EngineIsolation(instance, BUILDS, check, worker_present=present)
    worker.poll()
    assert calls == []
    worker.probe("baidu", startup=True)
    state = worker._states["baidu"]
    assert state.delay == 5 and "超时" in api.warning()
    for delay in (10, 20, 40, 60, 60):
        worker.probe("baidu")
        state.due = 0
        worker.probe("baidu")
        assert state.delay == delay
    assert calls == ["baidu"] * 6
    state.due = 0
    api.poll()
    assert seen.wait(3)
    ready.set()
    worker.poll()
    try:
        assert entered.wait(3)
        for _ in range(20):
            worker.poll()
        assert len(calls) == 7
    finally:
        release.set()
    deadline = time.monotonic() + 5
    while worker.paused():
        assert time.monotonic() < deadline
        time.sleep(0.01)
    worker.poll()
    assert not api.paused() and len(calls) == 7 and state.delay == 0


def test_timeout_and_log_lock_are_distinct(tmp_path, monkeypatch):
    import sys

    image = Path(sys.executable)

    def timeout(cmd, **opts):
        assert cmd == [str(image), "capabilities"]
        raise subprocess.TimeoutExpired(cmd, opts["timeout"])

    monkeypatch.setattr(subprocess, "check_output", timeout)
    with pytest.raises(EngineBusy) as exc:
        _check_image(image, {})
    assert exc.value.number == 258
    service = EngineIsolation(uid(), BUILDS, None)
    log = tmp_path / "stderr.log"
    log.touch()
    execution = dict(engine_build_id="bdu", stderr_path=str(log), job_name="Local\\Test-" + uid())
    with lock_engine_image(log), pytest.raises(ProcessNotStarted):
        JobHost(
            execution,
            lambda _: None,
            command=[str(image), "-V"],
            classify_start=True,
            isolation=service,
        )
    assert not service.paused()


def test_incompatible_replacement_never_resumes_a_paused_platform():
    def incompatible(_):
        raise Problem("portable_engine", "wrong build")

    engines = EngineIsolation(uid(), BUILDS, incompatible)
    engines.busy("bdu", 32)
    engines._states["baidu"].due = 0
    engines.probe("baidu")
    assert engines.reason("baidu") == "engine_incompatible"
    with pytest.raises(Problem):
        engines.probe("baidu", startup=True)
    assert engines.paused() == ("baidu",)
