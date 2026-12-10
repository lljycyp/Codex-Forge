import logging
import msvcrt
import re
import time
from contextlib import contextmanager
from datetime import datetime

from core.constants import LOG_PATH

MAX_LOG_BYTES = 10 * 1024 * 1024
MAX_LOG_ARCHIVES = 10
LOG_RETENTION_SECONDS = 7 * 86400


class LauncherLogHandler(logging.Handler):
    def __init__(self, path):
        super().__init__()
        self.path = path
        self.pending_rotation = path.with_suffix(".rotate")
        self.archive_pattern = re.compile(rf"{re.escape(path.stem)}\.\d{{8}}-\d{{6}}\.\d{{6,}}\.log")
        self.next_cleanup = 0.0
        self.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(name)s | %(message)s"))

    @contextmanager
    def _file_lock(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.with_suffix(".lock").open("a+b") as lock:
            # Lock one byte at offset zero. Windows supports locking past EOF.
            for attempt in range(50):
                try:
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if attempt == 49:
                        raise
                    time.sleep(0.005)
            try:
                yield
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)

    def _rotate(self, now, incoming_bytes=0):
        try:
            current = self.path.stat()
        except FileNotFoundError:
            self.pending_rotation.unlink(missing_ok=True)
            return False
        modified = datetime.fromtimestamp(current.st_mtime)
        if not current.st_size or (
            current.st_size + incoming_bytes <= MAX_LOG_BYTES
            and modified.date() == datetime.fromtimestamp(now).date()
            and not self.pending_rotation.exists()
        ):
            return False
        stamp = modified.strftime("%Y%m%d-%H%M%S")
        sequence = 1
        while True:
            archive = self.path.with_name(f"{self.path.stem}.{stamp}.{sequence:06d}.log")
            if not archive.exists():
                try:
                    self.path.rename(archive)
                except PermissionError:
                    # A Windows reader can deny rename but still allow append. Remember the
                    # rotation across processes because the next append changes the file date.
                    self.pending_rotation.touch()
                    return False
                self.pending_rotation.unlink(missing_ok=True)
                return True
            sequence += 1

    def _prune(self, now):
        archives = sorted(
            ((path.stat().st_mtime, path) for path in self.path.parent.iterdir()
             if self.archive_pattern.fullmatch(path.name) and path.is_file()),
            reverse=True,
        )
        for index, (modified, path) in enumerate(archives):
            if index >= MAX_LOG_ARCHIVES or modified <= now - LOG_RETENTION_SECONDS:
                path.unlink(missing_ok=True)
        self.next_cleanup = time.monotonic() + 60

    def maintain(self):
        with self._file_lock():
            now = time.time()
            self._rotate(now)
            self._prune(now)

    def emit(self, record):
        try:
            data = (self.format(record) + "\n").encode("utf-8", errors="backslashreplace")
            if len(data) > MAX_LOG_BYTES:
                suffix = " … [日志过长，已截断]\n".encode()
                data = data[:MAX_LOG_BYTES - len(suffix)].decode("utf-8", errors="ignore").encode() + suffix
            with self._file_lock():
                now = time.time()
                rotated = self._rotate(now, len(data))
                with self.path.open("ab") as stream:
                    stream.write(data)
                if rotated or time.monotonic() >= self.next_cleanup:
                    self._prune(now)
        except OSError:
            self.handleError(record)


_handler = LauncherLogHandler(LOG_PATH)


def maintain_logs():
    try:
        _handler.maintain()
    except OSError:
        pass  # A file held by another application can be retried on the next maintenance pass.


def get_logger(name):
    """获取文件日志器；日志不能写入标准输出，否则会破坏 Electron 解析结果。"""
    logging.addLevelName(logging.DEBUG, "调试")
    logging.addLevelName(logging.INFO, "信息")
    logging.addLevelName(logging.WARNING, "警告")
    logging.addLevelName(logging.ERROR, "错误")
    logging.addLevelName(logging.CRITICAL, "严重")
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    logger.addHandler(_handler)
    logger.propagate = False
    return logger
