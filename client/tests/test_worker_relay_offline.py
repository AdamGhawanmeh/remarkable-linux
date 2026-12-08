"""Offline tests for ui.workers.emit_from_worker: every worker-to-GUI delivery goes through
a relay on the GUI thread, so an owner deleted meanwhile is never emitted on.

Runs headless (QT_QPA_PLATFORM=offscreen).
Run: python3 -m unittest discover -s client/tests -p 'test_worker_relay_offline.py'
"""

from __future__ import annotations

import os
import re
import sys
import threading
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
CLIENT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(CLIENT / "src"), str(CLIENT / "tests"), str(CLIENT)]

import shiboken6  # noqa: E402
from PySide6.QtCore import QCoreApplication, QEventLoop, QObject, QThread, QTimer, Signal  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

APP = QApplication.instance() or QApplication([])

from ui.workers import emit_from_worker, install_relay  # noqa: E402


class Owner(QObject):
    done = Signal(int)
    failed = Signal(str)
    pair = Signal(str, int)


def spin(ms: int = 100) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()
    QCoreApplication.processEvents()


class WorkerRelayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        assert install_relay() is not None       # on the GUI thread, as the app does at start

    def setUp(self):
        self.errors: list[BaseException] = []
        self.hook = threading.excepthook
        threading.excepthook = lambda args: self.errors.append(args.exc_value)

    def tearDown(self):
        threading.excepthook = self.hook

    def run_worker(self, fn) -> None:
        thread = threading.Thread(target=fn)
        thread.start()
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(self.errors, [])

    def test_owner_deleted_before_the_worker_emits(self):
        owner, got = Owner(), []
        owner.done.connect(got.append)
        ready = threading.Event()

        def job():
            ready.wait(10)
            emit_from_worker(owner, owner.done.emit, 1)
        thread =threading.Thread(target=job)
        thread.start()
        shiboken6.delete(owner)
        ready.set()
        thread.join(10)
        self.assertFalse(thread.is_alive())
        spin()
        self.assertEqual(got, [])
        self.assertEqual(self.errors, [])

    def test_owner_deleted_after_the_worker_emitted_drops_the_delivery(self):
        owner, got = Owner(), []
        owner.done.connect(got.append)
        self.run_worker(lambda: emit_from_worker(owner, owner.done.emit, 1))
        self.assertEqual(got, [])                 # queued: nothing runs before the event loop
        shiboken6.delete(owner)
        spin()
        self.assertEqual(got, [])

    def test_live_owner_is_delivered_on_the_gui_thread(self):
        owner, got, threads = Owner(), [], []

        def slot(value):
            got.append(value)
            threads.append(QThread.currentThread())
        owner.done.connect(slot)
        self.run_worker(lambda: emit_from_worker(owner, owner.done.emit, 7))
        self.assertEqual(got, [])                 # only after the event loop runs
        spin()
        self.assertEqual(got, [7])
        self.assertEqual(shiboken6.getCppPointer(threads[0])[0],
                         shiboken6.getCppPointer(QCoreApplication.instance().thread())[0])

    def test_emits_from_one_worker_arrive_in_order(self):
        owner, got = Owner(), []
        owner.done.connect(got.append)

        def job():
            for i in (1, 2, 3):
                emit_from_worker(owner, owner.done.emit, i)
        self.run_worker(job)
        spin()
        self.assertEqual(got, [1, 2, 3])

    def test_on_the_gui_thread_it_runs_at_once(self):
        owner, got = Owner(), []
        owner.done.connect(got.append)
        emit_from_worker(owner, owner.done.emit, 5)
        self.assertEqual(got, [5])

    def test_error_text_computed_in_the_except_block_is_delivered(self):
        # Regression: a lambda closing over `err` ran late, after Python had deleted it.
        owner, got = Owner(), []
        owner.failed.connect(got.append)

        def job():
            try:
                raise ValueError("bad thing")
            except ValueError as err:
                emit_from_worker(owner, owner.failed.emit, f"{type(err).__name__}: {err}")
        self.run_worker(job)
        self.assertEqual(got, [])
        spin()
        self.assertEqual(got, ["ValueError: bad thing"])

    def test_multiple_arguments_are_passed_through(self):
        owner, got = Owner(), []
        owner.pair.connect(lambda a, b: got.append((a, b)))
        self.run_worker(lambda: emit_from_worker(owner, owner.pair.emit, "x", 2))
        spin()
        self.assertEqual(got, [("x", 2)])

    def test_no_call_site_passes_a_lambda(self):
        pattern = re.compile(r"emit_from_worker\(\s*[^,()]+,\s*lambda\b")
        found = []
        for path in (CLIENT / "src").rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            for match in pattern.finditer(text):
                found.append(f"{path.relative_to(CLIENT)}:{text.count(chr(10), 0, match.start()) + 1}")
        self.assertEqual(found, [], "pass the callable and eagerly computed args, not a lambda")


if __name__ == "__main__":
    unittest.main()
