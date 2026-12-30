"""Windows 便携实例内共享引擎可用性。只有故障和复查结果会写共享内存。"""

from contextlib import contextmanager
import ctypes
import logging
import mmap
import threading
import time

from upload_platform.domain.core import Problem


class EngineBusy(Problem):
    def __init__(self, image, stage, code, *, diagnostic=None):
        super().__init__(
            "portable_engine",
            f"{image.name} 暂不可用（{stage}，{code}）",
            diagnostic=diagnostic,
        )
        self.number, self.stage = code, stage


class _State(ctypes.Structure):
    _fields_ = [
        ("revision", ctypes.c_uint64),
        ("reason", ctypes.c_uint32),
        ("delay", ctypes.c_uint32),
        ("due", ctypes.c_double),
        ("stage", ctypes.c_wchar * 32),
    ]


_INCOMPATIBLE = 1
_TIMEOUT = 258
_NAMES = {"bilibili": "B 站", "baidu": "百度网盘", "gdrive": "Google Drive"}
log = logging.getLogger(__name__)


@contextmanager
def _mutex(name, wait=True):
    import win32event as events

    handle = events.CreateMutex(None, False, name)
    try:
        result = events.WaitForSingleObject(handle, events.INFINITE if wait else 0)
        if result == events.WAIT_TIMEOUT:
            yield False
        else:  # Includes an abandoned mutex after the previous owner exited.
            try:
                yield True
            finally:
                events.ReleaseMutex(handle)
    finally:
        handle.Close()


class EngineIsolation:
    """Both roles retain the same mapping. Never wait for an EXE under the state mutex."""

    def __init__(self, instance, builds, check, *, worker_present=None):
        self.instance = instance
        self.builds = builds
        self.check = check
        self.worker_present = worker_present
        self._name = "Local\\UploadPlatform-Engines-" + instance
        size = ctypes.sizeof(_State)
        self._memory = mmap.mmap(-1, size * len(_NAMES), tagname=self._name)
        self._states = {p: _State.from_buffer(self._memory, i * size) for i, p in enumerate(_NAMES)}
        self._guard = threading.Lock()
        self._checking = set()

    def reason(self, platform):
        state = self._states.get(platform)
        if state is None or not state.reason:
            return None
        return "engine_incompatible" if state.reason == _INCOMPATIBLE else "engine_unavailable"

    def paused(self):
        return tuple(p for p, state in self._states.items() if state.reason)

    def warning(self):
        if not self.paused():
            return ""
        parts = []
        for p, state in self._states.items():
            code = state.reason
            if p not in self.builds and not code:
                continue
            if code:
                reason = (
                    "能力检查超时"
                    if code == _TIMEOUT
                    else f"{state.stage}时文件占用，Windows {code}"
                )
                if code == _INCOMPATIBLE:
                    reason = "引擎校验失败"
                parts.append(f"{_NAMES[p]}引擎暂不可用（{reason}）")
            else:
                parts.append(f"{_NAMES[p]}可用")
        return "，".join(parts)

    def busy(self, build, number):
        for platform, expected in self.builds.items():
            if build == expected:
                self._publish(platform, number, stage="创建进程")
                break

    def _publish(self, platform, reason, revision=None, *, startup=False, stage=""):
        state = self._states[platform]
        with _mutex(self._name + "-state"):
            if revision is not None and state.revision != revision:
                return
            previous = state.reason
            state.revision += 1
            state.stage = stage
            if not (startup and state.reason and reason):
                state.delay = min(60, max(5, state.delay * 2)) if reason else 0
                state.due = time.monotonic() + state.delay
            state.reason = reason
        if reason:
            log.info("%s 引擎暂停，%s，原因码 %s", platform, stage, reason)
        elif previous:
            log.info("%s 引擎已恢复", platform)

    def probe(self, platform, *, startup=False):
        state = self._states[platform]
        observed = state.revision
        with _mutex(self._name + "-" + platform, wait=startup) as acquired:
            if not acquired:
                return
            with _mutex(self._name + "-state"):
                if not startup and (not state.reason or time.monotonic() < state.due):
                    return
                if startup and observed != state.revision and not state.reason:
                    return
                revision = state.revision
            try:
                self.check(platform)
            except EngineBusy as exc:
                self._publish(platform, exc.number, revision, startup=startup, stage=exc.stage)
            except Problem:
                if startup:
                    raise
                self._publish(platform, _INCOMPATIBLE, revision, stage="能力校验")
                log.exception("%s 引擎复查失败", platform)
            else:
                self._publish(platform, 0, revision)

    def _background(self, platform):
        try:
            if self.worker_present is None or not self.worker_present():
                self.probe(platform)
        except Exception:
            log.exception("无法复查 %s 引擎", platform)
        finally:
            with self._guard:
                self._checking.discard(platform)

    def poll(self):
        now = time.monotonic()
        for platform, state in self._states.items():
            if not state.reason or now < state.due:
                continue
            with self._guard:
                if platform in self._checking:
                    continue
                self._checking.add(platform)
            threading.Thread(target=self._background, args=(platform,), daemon=True).start()
