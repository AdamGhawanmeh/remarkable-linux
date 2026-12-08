"""P6: "Keep password protection" exports a PDF-backed document with the SOURCE PDF's own
security handler (3.29 PdfExporter::endExport saves with FPDF_NO_INCREMENTAL, so the source's
encryption is kept): same algorithm (/V, /R, crypt filter /CFM) and same /P, opened with the
password given. Without a password nothing is encrypted. Synthetic PDFs made in the test.

Run: python3 -m unittest discover -s client/tests -p 'test_parity_p6_offline.py'
"""

from __future__ import annotations

import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / "src"), str(HERE), str(HERE.parent)]

from PySide6.QtWidgets import QApplication  # noqa: E402

APP = QApplication.instance() or QApplication([])

from pypdf import PdfReader, PdfWriter  # noqa: E402
from pypdf.constants import UserAccessPermissions  # noqa: E402

from demo_library import LOREM, make_pdf  # noqa: E402
from ui.export import export_pdf, source_security  # noqa: E402
from ui.pages import PageContent, PdfFile  # noqa: E402

USER_PASSWORD = "synthetic-user-pw"

# source algorithm -> (/V, /R, crypt filter method or None)
EXPECTED = {
    "RC4-40": (1, 2, None),
    "RC4-128": (2, 3, None),
    "AES-128": (4, 4, "/AESV2"),
    "AES-256": (5, 6, "/AESV3"),
}


class StubPages:
    """The part of DocumentPages the PDF export reads: one blank-ink page per PDF page."""

    def __init__(self, pdf_path: Path, count: int) -> None:
        self.pdf_path = pdf_path
        self.pdf = PdfFile(pdf_path)
        self.doc = SimpleNamespace(name="Synthetic")
        self.pages = [(None, i) for i in range(count)]

    def content(self, index: int) -> PageContent:
        scene, pdf_page = self.pages[index]
        return PageContent(scene, self.pdf, pdf_page)

    def close(self) -> None:
        self.pdf.close()


def encryption_of(path: Path) -> tuple[int, int, str | None, int]:
    """(/V, /R, the stream crypt filter's /CFM or None, /P as unsigned 32 bits)."""
    entry = PdfReader(path).trailer["/Encrypt"].get_object()
    method = None
    if "/CF" in entry:
        filters = entry["/CF"].get_object()
        method = str(filters[str(entry["/StmF"])].get_object()["/CFM"])
    return int(entry["/V"]), int(entry["/R"]), method, int(entry["/P"]) & 0xFFFFFFFF


class KeepProtectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.plain = make_pdf("Synthetic", [[LOREM], [LOREM]])

    def source(self, algorithm: str) -> Path:
        """An encrypted copy: no user password (QtPdf opens it), an owner password, and a
        restricted /P so a kept /P is told from the default one."""
        writer = PdfWriter(clone_from=PdfReader(io.BytesIO(self.plain)))
        writer.encrypt(user_password="", owner_password="synthetic-owner", algorithm=algorithm,
                       permissions_flag=UserAccessPermissions.PRINT | UserAccessPermissions.EXTRACT)
        path = self.dir / f"source-{algorithm}.pdf"
        writer.write(path)
        return path

    def export(self, source: Path, **kw) -> Path:
        pages = StubPages(source, 2)
        try:
            return export_pdf(pages, self.dir / f"out-{source.stem}.pdf", **kw)
        finally:
            pages.close()

    def test_the_source_algorithm_and_permissions_are_kept(self):
        for algorithm, (version, revision, method) in EXPECTED.items():
            with self.subTest(algorithm=algorithm):
                source = self.source(algorithm)
                self.assertEqual(encryption_of(source)[:3], (version, revision, method))
                out = self.export(source, password=USER_PASSWORD)
                got = encryption_of(out)
                self.assertEqual(got[:3], (version, revision, method))
                self.assertEqual(got[3], encryption_of(source)[3])
                reader = PdfReader(out)
                self.assertTrue(reader.is_encrypted)
                self.assertFalse(reader.decrypt("wrong"))
                self.assertTrue(reader.decrypt(USER_PASSWORD))
                self.assertEqual(len(reader.pages), 2)

    def test_the_given_password_replaces_the_sources(self):
        out = self.export(self.source("RC4-128"), password=USER_PASSWORD)
        self.assertFalse(PdfReader(out).decrypt(""))          # the source's empty user password is gone

    def test_no_password_writes_an_unencrypted_pdf(self):
        for algorithm in EXPECTED:
            with self.subTest(algorithm=algorithm):
                out = self.export(self.source(algorithm))
                self.assertFalse(PdfReader(out).is_encrypted)
                self.assertNotIn(b"/Encrypt", out.read_bytes())

    def test_an_unencrypted_source_keeps_the_aes_256_default(self):
        source = self.dir / "plain.pdf"
        source.write_bytes(self.plain)
        out = self.export(source, password=USER_PASSWORD)
        self.assertEqual(encryption_of(out)[:3], EXPECTED["AES-256"])
        self.assertTrue(PdfReader(out).decrypt(USER_PASSWORD))

    def test_source_security_reads_each_handler(self):
        for algorithm in EXPECTED:
            with self.subTest(algorithm=algorithm):
                reader = PdfReader(self.source(algorithm))
                self.assertEqual(source_security(reader)[0], algorithm)
                self.assertEqual(source_security(reader)[1] & 0xFFFFFFFF, encryption_of(self.source(algorithm))[3])
        self.assertIsNone(source_security(None))
        self.assertIsNone(source_security(PdfReader(io.BytesIO(self.plain))))


if __name__ == "__main__":
    unittest.main()
