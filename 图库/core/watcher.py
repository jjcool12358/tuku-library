"""入库目录轮询。用轮询而不是 ReadDirectoryChangesW：
1000 条的规模下，1.5 秒一次的 listdir 开销可以忽略，换来的是零依赖、不会漏事件。
"""
from __future__ import annotations

import threading
import time
from pathlib import Path

from . import cad, config, db, ingest

SETTLE_SECONDS = 1.2   # 文件大小连续这么久不变，才算写完（CAD 写盘是瞬时的，但防同步盘）


class Watcher(threading.Thread):
    def __init__(self, on_event=None, lock: threading.Lock | None = None):
        super().__init__(daemon=True, name="tuku-watcher")
        self.stop_flag = threading.Event()
        self.on_event = on_event
        self.lock = lock
        self.pending: dict[str, tuple[int, float]] = {}
        self.last: dict | None = None
        self.exe = None

    def run(self) -> None:
        self.exe = cad.find_accoreconsole(config.load_config().get("accoreconsole", ""))
        if self.on_event:
            self.on_event({"type": "engine",
                           "msg": f"转换引擎: {self.exe}" if self.exe else "未找到 AutoCAD 转换引擎"})
        while not self.stop_flag.is_set():
            try:
                self.tick()
            except Exception as e:  # noqa: BLE001
                if self.on_event:
                    self.on_event({"type": "error", "msg": f"{type(e).__name__}: {e}"})
            self.stop_flag.wait(1.5)

    def stop(self) -> None:
        self.stop_flag.set()

    def tick(self) -> None:
        inbox = config.inbox_path()
        if not inbox.exists():
            return
        candidates = []
        for p in inbox.iterdir():
            if not p.is_file() or p.suffix.lower() not in config.SUPPORTED_EXT:
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            candidates.append((st.st_mtime_ns, p.name, p, st))
        candidates.sort(key=lambda item: (item[0], item[1]))
        for _mtime_ns, _name, p, st in candidates:
            key = str(p)
            prev = self.pending.get(key)
            if prev is None or prev[0] != st.st_size:
                self.pending[key] = (st.st_size, time.time())
                continue
            if time.time() - prev[1] < SETTLE_SECONDS:
                continue
            self.pending.pop(key, None)
            if self.lock is not None:
                if not self.lock.acquire(blocking=False):
                    continue
                try:
                    if db.file_already_done(p):
                        continue
                    r = ingest.ingest_file(p, exe=self.exe)
                finally:
                    self.lock.release()
            else:
                if db.file_already_done(p):
                    continue
                r = ingest.ingest_file(p, exe=self.exe)
            self.last = r
            if self.on_event:
                self.on_event({"type": "ingest", **r})
