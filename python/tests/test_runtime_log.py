import os
import logging
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from core.logger import LOG_RETENTION_SECONDS, MAX_LOG_ARCHIVES, MAX_LOG_BYTES, LauncherLogHandler


class RuntimeLogTests(unittest.TestCase):
    def test_two_processes_rotate_shared_log_without_losing_lines(self):
        worker = """
import sys
import time
from pathlib import Path
from core import logger

path, name = sys.argv[1:]
logger.MAX_LOG_BYTES = 4096
handler = logger.LauncherLogHandler(Path(path))
ready = Path(path).parent
(ready / f'{name}.ready').touch()
deadline = time.monotonic() + 10
while not all((ready / f'{peer}.ready').exists() for peer in ('A', 'B')):
    if time.monotonic() > deadline:
        raise RuntimeError('peer did not start')
    time.sleep(0.005)
for number in range(120):
    record = logger.logging.LogRecord(name, 20, '', 0, f'{name}:{number}', (), None)
    handler.handle(record)
"""
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "launcher.log"
            python_root = Path(__file__).resolve().parents[1]
            env = {**os.environ, "PYTHONPATH": str(python_root)}
            with (
                subprocess.Popen([sys.executable, "-c", worker, str(log), "A"], env=env, stderr=subprocess.PIPE) as a,
                subprocess.Popen([sys.executable, "-c", worker, str(log), "B"], env=env, stderr=subprocess.PIPE) as b,
            ):
                for process in (a, b):
                    _, errors = process.communicate(timeout=20)
                    self.assertEqual((process.returncode, errors), (0, b""))
            files = list(log.parent.glob("*.log"))
            self.assertGreater(len(files), 1)
            self.assertTrue(all(file.stat().st_size <= 4096 for file in files))
            messages = [line.rsplit(" | ", 1)[1] for file in files for line in file.read_text(encoding="utf-8").splitlines()]
            self.assertCountEqual(messages, [f"{name}:{i}" for name in ("A", "B") for i in range(120)])

    def test_size_day_age_and_archive_limits(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "launcher.log"
            handler = LauncherLogHandler(log)
            now = time.time()
            for index in range(MAX_LOG_ARCHIVES + 2):
                archive = log.with_name(f"launcher.20260101-000000.{index:06d}.log")
                archive.touch()
                os.utime(archive, (now - index - 60, now - index - 60))
            expired = log.with_name("launcher.20260101-000000.000099.log")
            expired.touch()
            os.utime(expired, (now - LOG_RETENTION_SECONDS - 1,) * 2)
            unrelated = log.with_name("other.log")
            unrelated.touch()

            with log.open("wb") as output:
                output.truncate(MAX_LOG_BYTES + 1)
            handler.maintain()
            archives = list(log.parent.glob("launcher.*.log"))
            self.assertEqual(len(archives), MAX_LOG_ARCHIVES)
            self.assertTrue(any(path.stat().st_size == MAX_LOG_BYTES + 1 for path in archives))
            self.assertFalse(expired.exists())
            self.assertTrue(unrelated.exists())
            self.assertFalse(log.exists())

    def test_previous_day_rotates_without_a_write(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "launcher.log"
            log.write_bytes(b"previous day\n")
            os.utime(log, (time.time() - 86400 * 2,) * 2)
            LauncherLogHandler(log).maintain()
            self.assertFalse(log.exists())
            archive, = log.parent.glob("launcher.*.log")
            self.assertEqual(archive.read_bytes(), b"previous day\n")

    def test_age_limit_also_applies_below_archive_count_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "launcher.20260101-000000.000001.log"
            archive.touch()
            past = time.time() - LOG_RETENTION_SECONDS - 1
            os.utime(archive, (past, past))
            LauncherLogHandler(root / "launcher.log").maintain()
            self.assertFalse(archive.exists())

    def test_reader_can_block_rotation_without_losing_messages(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "launcher.log"
            log.write_bytes(b"previous day\n")
            os.utime(log, (time.time() - 86400 * 2,) * 2)
            with log.open("rb"):
                for text in ("first", "second"):
                    # Separate handlers exercise the marker used by short-lived processes.
                    LauncherLogHandler(log).handle(logging.LogRecord("test", 20, "", 0, text, (), None))
                self.assertEqual(list(log.parent.glob("launcher.*.log")), [])
                contents = log.read_text(encoding="utf-8")
                self.assertIn(" | first\n", contents)
                self.assertIn(" | second\n", contents)

            LauncherLogHandler(log).handle(logging.LogRecord("test", 20, "", 0, "third", (), None))
            archive, = log.parent.glob("launcher.*.log")
            self.assertEqual(archive.read_text(encoding="utf-8"), contents)
            self.assertIn(" | third\n", log.read_text(encoding="utf-8"))
            self.assertFalse(log.with_suffix(".rotate").exists())
