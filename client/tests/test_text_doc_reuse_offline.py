"""Offline tests that typed-text layout reuses one QTextDocument per thread
(renderer._qt_blocks) and still lays out exactly as a fresh document would. All text is
synthetic.

Run: python3 -m unittest discover -s client/tests -p 'test_*offline.py'
"""

from __future__ import annotations

import os
import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import shiboken6  # noqa: E402
from PySide6.QtGui import QGuiApplication  # noqa: E402

from viewer import renderer as R  # noqa: E402
from viewer.rm_parser import Paragraph, ParagraphStyle as P, TextBlock, TextSpan  # noqa: E402

APP = QGuiApplication.instance() or QGuiApplication([])
R.ensure_fonts()


def para(style: P, text: str, **kw) -> Paragraph:
    return Paragraph(style, [TextSpan(text, **kw)] if text else [])


def block(width: float, *paragraphs: Paragraph) -> TextBlock:
    return TextBlock(40.0, 120.0, width, list(paragraphs))


BLOCKS = {
    "plain": block(900.0, para(P.PARAGRAPH, "Hello"), para(P.PARAGRAPH, "world")),
    "styles": block(900.0, para(P.TITLE, "A title"), para(P.SUBHEADING, "A subheading"),
                    para(P.SUBHEADING_2, "Another"), para(P.PARAGRAPH, "Body", bold=True)),
    "list": block(700.0, para(P.BULLETPOINT, "one"), para(P.BULLETPOINT_INDENTED, "two"),
                  para(P.NUMBERED_LIST, "three"), para(P.CHECKBOX_UNCHECKED, "four")),
    "wrap": block(500.0, para(P.PARAGRAPH, "Hello " + "word " * 80), para(P.PARAGRAPH, "tail")),
    "empty": block(900.0, para(P.PARAGRAPH, "")),
    "narrow": block(260.0, para(P.TITLE, "Narrow heading text"), para(P.PARAGRAPH, "some wrapped body text here")),
}


def laid(name: str, fresh: bool) -> list:
    """layout_text of BLOCKS[name], in a new document when `fresh` (the thread's is dropped)."""
    if fresh:
        for attr in ("doc", "layout", "option"):
            R._TLS.__dict__.pop(attr, None)
    scene = type("Scene", (), {"text": BLOCKS[name], "to_page": staticmethod(lambda x, y: (x, y))})()
    return R.layout_text(scene, R.qt_measure)


def cpp(obj) -> int:
    return shiboken6.getCppPointer(obj)[0]


class DocReuseTests(unittest.TestCase):
    def test_parity_with_fresh_document(self):
        for name in ("plain", "styles", "plain", "list", "styles", "wrap", "empty", "narrow", "wrap", "list"):
            reference = laid(name, fresh=True)
            self.assertEqual(laid(name, fresh=False), reference, name)       # the reused document

    def test_empty_block_lays_out_one_line(self):
        reference = laid("empty", fresh=True)
        self.assertEqual(len(reference), 1)
        # first call on a thread (no document yet), then again on the reused document
        R._TLS.__dict__.pop("doc", None)
        self.assertEqual(laid("empty", fresh=False), reference)
        self.assertEqual(laid("empty", fresh=False), reference)
        # after a non-empty call on the same document
        for name in ("plain", "wrap", "styles"):
            laid(name, fresh=False)
            lines = laid("empty", fresh=False)
            self.assertEqual(len(lines), 1, name)
            self.assertEqual(lines, reference, name)

    def test_interleaved_order(self):
        order = ["plain", "empty", "styles", "plain", "empty", "list", "styles"]
        references = [laid(n, fresh=True) for n in order]
        R._TLS.__dict__.pop("doc", None)
        for name, reference in zip(order, references):
            self.assertEqual(laid(name, fresh=False), reference, name)
        for name in ("wrap", "empty", "narrow", "plain", "wrap", "empty"):
            self.assertEqual(laid(name, fresh=False), laid(name, fresh=True), name)

    def test_same_document_and_layout_on_one_thread(self):
        laid("plain", fresh=False)
        doc, layout = R._TLS.doc, R._TLS.doc.documentLayout()
        pointer = cpp(layout)
        laid("wrap", fresh=False)
        self.assertIs(R._TLS.doc, doc)
        self.assertEqual(cpp(R._TLS.doc.documentLayout()), pointer)
        self.assertEqual(cpp(R._TLS.doc), cpp(doc))

    def test_other_thread_has_its_own_document(self):
        main_lines = laid("styles", fresh=False)
        main_doc = R._TLS.doc
        seen = {}

        def work():
            seen["lines"] = laid("styles", fresh=False)
            seen["doc"] = R._TLS.doc
            seen["ptr"] = cpp(R._TLS.doc)
            seen["again"] = laid("styles", fresh=False)
            seen["same"] = R._TLS.doc is seen["doc"]

        t = threading.Thread(target=work)
        t.start()
        t.join()
        self.assertIsNot(seen["doc"], main_doc)
        self.assertNotEqual(seen["ptr"], cpp(main_doc))
        self.assertTrue(seen["same"])
        self.assertEqual(seen["lines"], main_lines)
        self.assertEqual(seen["again"], main_lines)
        self.assertIs(R._TLS.doc, main_doc)


if __name__ == "__main__":
    unittest.main()
