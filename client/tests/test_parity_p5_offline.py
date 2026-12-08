"""P5: the logout sync's check-files pass (3.29 RequestMissingHashesAction with isLogout:
POST /sync/v3/check-files, reason Logout, once per entry plus "root"; the blobs the cloud
reports missing are uploaded again) and its place in the app's logout, before the tokens
are dropped. Synthetic ids and an in-memory fake cloud.

Run: python3 -m unittest discover -s client/tests -p 'test_parity_p5_offline.py'
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / "src"), str(HERE)]

from PySide6.QtCore import QCoreApplication  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from ui.quick.app import QuickApp, configure, prepare  # noqa: E402

prepare()
app = QApplication.instance() or QApplication([])
configure(app)

import test_missing_hashes_offline as mh  # noqa: E402
from core.auth import HttpResponse  # noqa: E402
from fakecloud import sha  # noqa: E402
from ui.workers import Account  # noqa: E402

PDF, EPUB, NOTE = mh.PDF, mh.EPUB, mh.NOTE


class LogoutCheckTests(mh.Base):
    def test_one_check_per_entry_and_root_with_reason_logout(self):
        self.sync.refresh()
        with self.assertLogs("rm.sync", "INFO") as logs:
            summary = self.sync.logout_check()
        self.assertTrue(any("Logout request - checking 4 entries" in line for line in logs.output))
        requests = self.cloud.check_files_requests
        self.assertEqual(len(requests), 4)
        self.assertEqual({r["reason"] for r in requests}, {"Logout"})
        self.assertEqual(sorted(r["filename"] for r in requests), sorted([PDF, EPUB, NOTE, "root"]))
        by_name = {r["filename"]: r["files"] for r in requests}
        for doc_id in (PDF, EPUB, NOTE):
            with self.subTest(doc=doc_id):
                expected = {self.sync.tree.get(doc_id).hash} | {sha(d) for d in self.cloud.docs[doc_id].values()}
                self.assertEqual(set(by_name[doc_id]), expected)
                self.assertEqual(by_name[doc_id][0], self.sync.tree.get(doc_id).hash)
        self.assertEqual(by_name["root"], [self.sync.root.hash])
        self.assertTrue(all(m == "POST" for m, p, _ in self.cloud.calls if p == "/sync/v3/check-files"))
        self.assertEqual(summary, {"checked": 4, "missing": 0, "reuploaded": 0, "not_found": 0})

    def test_nothing_is_downloaded_by_the_check(self):
        self.sync.refresh()
        before = len(self.cloud.blob_requests())
        self.sync.logout_check()
        self.assertEqual(len(self.cloud.blob_requests()), before)

    def test_a_missing_hash_held_locally_is_uploaded_again(self):
        self.sync.refresh()
        h_content = self.file_hash(PDF, f"{PDF}.content")
        self.cloud.blobs.pop(h_content)
        self.cloud.check_files_missing = [h_content]
        summary = self.sync.logout_check()
        self.assertEqual(self.cloud.blobs[h_content], self.cloud.docs[PDF][f"{PDF}.content"])
        puts = self.puts_of(h_content)
        self.assertEqual(len(puts), 1)
        self.assertEqual(puts[0]["rm-filename"], f"{PDF}.content")
        self.assertEqual(summary, {"checked": 4, "missing": 1, "reuploaded": 1, "not_found": 0})

    def test_a_missing_hash_held_nowhere_is_counted_not_found(self):
        self.sync.refresh()
        ghost = sha(b"synthetic nobody has this")
        self.cloud.check_files_missing = [ghost]
        summary = self.sync.logout_check()
        self.assertEqual(self.cloud.puts(), [])
        self.assertEqual(summary, {"checked": 4, "missing": 1, "reuploaded": 0, "not_found": 1})

    def test_a_failed_check_does_not_stop_the_others(self):
        self.sync.refresh()
        self.cloud.fail_next = [400]                       # the first check-files POST
        with self.assertLogs("rm.sync", "WARNING") as logs:
            summary = self.sync.logout_check()
        self.assertTrue(any("check-files for" in line and "failed" in line for line in logs.output))
        self.assertEqual(summary["checked"], 3)
        self.assertEqual(len(self.cloud.check_files_requests), 3)      # the failed one never reached the fake

    def test_every_check_failing_still_returns(self):
        self.sync.refresh()
        self.gate.replies["/sync/v3/check-files"] = HttpResponse(400, {}, b"")
        with self.assertLogs("rm.sync", "WARNING"):
            summary = self.sync.logout_check()
        self.assertEqual(summary, {"checked": 0, "missing": 0, "reuploaded": 0, "not_found": 0})

    def test_no_library_sends_nothing(self):
        with self.assertLogs("rm.sync", "INFO") as logs:
            summary = self.sync.logout_check()           # never refreshed: no root
        self.assertTrue(any("logout sync request ignored - library not ready" in line for line in logs.output))
        self.assertEqual(summary["checked"], 0)
        self.assertEqual(self.cloud.check_files_requests, [])

    def test_a_normal_refresh_never_calls_check_files(self):
        self.cloud.missing_hashes = [sha(b"x")]
        self.sync.refresh()
        self.sync.refresh()
        self.assertNotIn("/sync/v3/check-files", self.cloud.requests)
        self.assertEqual(self.cloud.check_files_requests, [])


class _Waiter:
    def __init__(self, name: str, order: list) -> None:
        self.name, self.order = name, order

    def wait(self, *_args) -> bool:
        self.order.append(f"wait:{self.name}")
        return True


class AppWiringTests(mh.Base):
    def fake_app(self, order: list):
        return SimpleNamespace(source=SimpleNamespace(sync=self.sync, cached_only=False),
                               outgoing=_Waiter("outgoing", order), syncer=_Waiter("syncer", order),
                               mutator=_Waiter("mutator", order))

    def test_logout_sync_waits_for_pending_work_then_checks(self):
        self.sync.refresh()
        order: list = []
        QuickApp._logout_sync(self.fake_app(order))
        self.assertEqual(order, ["wait:outgoing", "wait:syncer", "wait:mutator"])
        self.assertEqual(len(self.cloud.check_files_requests), 4)

    def test_logout_sync_without_a_library_sends_nothing(self):
        order: list = []
        QuickApp._logout_sync(self.fake_app(order))         # never refreshed
        self.assertEqual(order, [])
        self.assertEqual(self.cloud.check_files_requests, [])

    def test_logout_passes_the_check_only_when_not_cached_only(self):
        for cached_only in (False, True):
            with self.subTest(cached_only=cached_only):
                calls: list = []
                fake = SimpleNamespace(
                    source=SimpleNamespace(cached_only=cached_only),
                    account=SimpleNamespace(logout=lambda **kw: calls.append(kw)),
                    _go_offline=lambda: None, _forget_library=lambda: None, _logout_sync=lambda: None)
                QuickApp.logout(fake)
                self.assertEqual(calls[0]["remote"], not cached_only)
                if cached_only:
                    self.assertIsNone(calls[0]["before"])
                else:
                    self.assertIs(calls[0]["before"], fake._logout_sync)


class AccountLogoutTests(unittest.TestCase):
    def run_logout(self, remote: bool, before, after=None) -> list:
        order: list = []
        auth = SimpleNamespace(unpair=lambda remote: order.append(f"unpair:{remote}"))
        account = Account(auth)
        done: list = []
        account.loggedOut.connect(lambda: done.append(True))
        account.logout(remote=remote, after=after or (lambda: order.append("after")),
                       before=(lambda: (order.append("before"), before())[1]) if before else None)
        self.assertTrue(account.wait(10000))
        QCoreApplication.processEvents()
        self.assertEqual(done, [True])
        return order

    def test_before_runs_ahead_of_unpair(self):
        self.assertEqual(self.run_logout(True, lambda: None), ["before", "unpair:True", "after"])

    def test_a_failing_before_does_not_stop_the_logout(self):
        def boom():
            raise RuntimeError("synthetic failure")
        with self.assertLogs("rm.ui.workers", "WARNING"):
            order = self.run_logout(True, boom)
        self.assertEqual(order, ["before", "unpair:True", "after"])

    def test_before_is_skipped_for_a_local_logout(self):
        self.assertEqual(self.run_logout(False, lambda: None), ["unpair:False", "after"])


if __name__ == "__main__":
    unittest.main()
