"""Use real fixture processes on private image copies, outside production packaging."""

from contextlib import contextmanager
from dataclasses import replace
import json
import shutil
import subprocess
import time

import pywintypes
import win32con
import win32file

from upload_platform.domain.core import uid
from upload_platform.infrastructure.engine_isolation import EngineIsolation


@contextmanager
def lock_engine_image(image):
    deadline = time.monotonic() + 3
    while True:
        try:
            handle = win32file.CreateFile(
                str(image), win32con.GENERIC_READ, 0, None, win32con.OPEN_EXISTING, 0, None
            )
            break
        except pywintypes.error as exc:
            if exc.winerror != 32 or time.monotonic() >= deadline:
                raise
            time.sleep(0.02)
    try:
        yield
    finally:
        handle.Close()


def isolate(database, tmp_path, platform):
    engine = getattr(database.config, platform)
    image = shutil.copyfile(engine.executable, tmp_path / f"isolated-{platform}.exe")
    engine = replace(engine, executable=image)
    # The Bilibili HTTP fixture overrides a publishing flag in its static capability file.
    fixed = engine.capabilities()
    original = json.loads(subprocess.check_output([str(image), "capabilities"], timeout=10))
    assert original["engine_build_id"] == engine.build_id

    def check(name):
        assert name == platform
        data = subprocess.check_output([str(image), "capabilities"], timeout=10)
        assert json.loads(data) == original and engine.capabilities() == fixed

    isolation = EngineIsolation(uid(), {platform: engine.build_id}, check)
    database.config = replace(database.config, isolation=isolation, **{platform: engine})
    return isolation, image
