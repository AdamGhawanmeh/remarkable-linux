"""Offline tests for three 3.29 parity changes (synthetic ids only):

- Switching the current layer is one undo step (set-current-layer, 0x140958470): undo
  puts the previous layer back, redo this one, nothing is pushed for the same layer.
- Erase all (ClearPage, createEraseItemsActions 0x1409931c0) detaches the anchored groups
  it empties and removes their anchor, in the same undo step as the strokes; a group
  that still holds an image stays; a page without text is as before.
- anchorItems' leftover loose clusters ("(r)", 0x14096ca70 -> 0x140977bf0) each become
  their own Vertical group (threshold 35.748032), whatever they lie over.

Run: python3 -m unittest discover -s client/tests -p 'test_parity_p1_p2_offline.py'
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / "src"), str(HERE), str(HERE.parent / "tools")]
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import test_anchoring_offline as ta  # noqa: E402
import test_edits_offline as te  # noqa: E402
import test_layers_offline as tl  # noqa: E402
import test_pdf_highlights_offline as th  # noqa: E402
from core.sync import SyncClient  # noqa: E402
from fakecloud import paired_auth  # noqa: E402
from rmfixtures import (group_item, image_entries, image_item, image_value, images_table,  # noqa: E402
                        scene_tree, tree_node)
from ui.library import LibrarySource  # noqa: E402
from viewer import rm_anchor  # noqa: E402
from viewer import rm_anchoring as ra  # noqa: E402
from viewer import rm_stroke as s  # noqa: E402
from viewer import rm_writer as w  # noqa: E402
from viewer.rm_parser import parse  # noqa: E402

LAYER, ZERO, GROUP = ta.LAYER, ta.ZERO, ta.GROUP
NOW = te.NOW
PAGE1 = te.PAGE1


# ------------------------------------------------------------------ 1. the current layer is an undo step

class CurrentLayerUndoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.cloud = tl.layer_cloud(w.blank_page(tl.TABLET))
        self.source = LibrarySource(SyncClient(paired_auth(self.dir / "auth", self.cloud), self.dir / "cache"),
                                    editable=("throwaway",))
        self.doc = self.source.refresh().get(te.THROWAWAY)

    def scene(self):
        return parse(self.source.staged(self.source.sync.tree.get(te.THROWAWAY)).page(PAGE1))

    def test_switching_layer_is_one_undo_step_that_undo_and_redo_swap(self):
        self.source.add_layer(self.doc, PAGE1, NOW)                         # Layer 2, now current
        layer2 = self.scene().layers[1].node_id
        self.assertEqual(self.scene().current_layer, layer2)
        depth = self.source.undo_depth(self.doc, PAGE1)
        self.assertIsNotNone(self.source.set_current_layer(self.doc, PAGE1, 0, NOW + 1))
        self.assertEqual(self.source.undo_depth(self.doc, PAGE1), depth + 1)
        self.assertEqual(self.scene().current_layer, w.LAYER_1)
        self.assertTrue(self.source.undo(self.doc, PAGE1, NOW + 2))
        self.assertEqual(self.scene().current_layer, layer2)
        self.assertEqual(self.source.undo_depth(self.doc, PAGE1), depth)
        self.assertEqual(len(self.scene().layers), 2)                       # only the switch was undone
        self.assertTrue(self.source.redo(self.doc, PAGE1, NOW + 3))
        self.assertEqual(self.scene().current_layer, w.LAYER_1)
        self.assertTrue(self.source.undo(self.doc, PAGE1, NOW + 4))
        self.assertEqual(self.scene().current_layer, layer2)

    def test_switching_to_the_current_layer_pushes_nothing(self):
        self.source.add_layer(self.doc, PAGE1, NOW)
        self.assertIsNotNone(self.source.set_current_layer(self.doc, PAGE1, 0, NOW + 1))
        depth = self.source.undo_depth(self.doc, PAGE1)
        pending = len(self.source.sync.edits.of(te.THROWAWAY))
        self.assertIsNone(self.source.set_current_layer(self.doc, PAGE1, 0, NOW + 2))
        self.assertEqual(self.source.undo_depth(self.doc, PAGE1), depth)
        self.assertEqual(len(self.source.sync.edits.of(te.THROWAWAY)), pending)


# ------------------------------------------------------------------ 2. Erase all detaches emptied groups

def group_page(extra: bytes = b"", text: bool = True) -> bytes:
    """The text page with an anchored group (1:30, anchored to the last character) holding two strokes."""
    blocks = (ta.group_blocks(GROUP, (1, 31), (1, 25), 480.0)
              + ta.line_block(GROUP, (1, 32), ta.pts(0.0, 60.0, 0.0))
              + ta.line_block(GROUP, (1, 33), ta.pts(0.0, 60.0, 10.0), (1, 32)))
    return ta.text_page(blocks + extra) if text else w.blank_page(ta.TABLET) + blocks + extra


class EraseAllGroupTests(ta.Estimated):
    @classmethod
    def setUpClass(cls):
        ta.LibraryTests.setUpClass()

    start = ta.LibraryTests.start
    page = ta.LibraryTests.page
    restarted = ta.LibraryTests.restarted

    def state(self, page: bytes):
        blocks = w.split(page)[1]
        return (ta.scene_state(page), ta.anchors_of(page), w.tree_parents(blocks).get(GROUP),
                [n for n, _ in s.group_nodes(blocks, LAYER)])

    def test_erase_all_deletes_the_strokes_detaches_the_group_and_removes_its_anchor(self):
        self.start(group_page())
        before = self.state(self.page())
        self.assertEqual((before[2], before[3]), (LAYER, [GROUP]))
        depth = self.source.undo_depth(self.doc, PAGE1)
        self.assertIsNotNone(self.source.clear_lines_in_layer(self.doc, PAGE1, None, NOW))
        self.assertEqual(self.source.undo_depth(self.doc, PAGE1), depth + 1)
        after = self.state(self.page())
        self.assertEqual(parse(self.page()).strokes, [])
        self.assertEqual(after[2], ZERO)                                    # detached: a SceneTreeMove to 0:0
        self.assertEqual(after[3], [])
        self.assertEqual(after[1][GROUP].char_id, ZERO)                     # its anchor removed
        self.assertEqual(self.state(self.page(self.restarted())), after)
        # One undo step puts the strokes, the group under its layer and its anchor back.
        self.assertTrue(self.source.undo(self.doc, PAGE1, NOW + 1))
        self.assertEqual(self.state(self.page()), before)
        self.assertEqual(self.state(self.page(self.restarted())), before)
        self.assertEqual(self.source.undo_depth(self.doc, PAGE1), depth)
        # Redo repeats it.
        self.assertTrue(self.source.redo(self.doc, PAGE1, NOW + 2))
        self.assertEqual(self.state(self.page()), after)
        self.assertTrue(self.source.undo(self.doc, PAGE1, NOW + 3))
        self.assertEqual(self.state(self.page()), before)

    def test_a_group_that_still_holds_an_image_is_not_detached(self):
        # append_image only takes layers, so the image item is built by hand, inside GROUP.
        vertices = [(480.0, 600.0, 0.0, 0.0), (540.0, 600.0, 1.0, 0.0),
                    (540.0, 660.0, 1.0, 1.0), (480.0, 660.0, 0.0, 1.0)]
        header, blocks = w.split(group_page())
        info = [n for n, b in enumerate(blocks) if b.type == w.BLOCK_SCENE_INFO]
        self.assertEqual(len(info), 1)
        table = w.split(w.V6_HEADER + images_table(image_entries({tl.KEY_A: tl.NAME_A})))[1]
        blocks[info[0] + 1:info[0] + 1] = table
        page = w.join(header, blocks) + image_item(GROUP, (1, 40), image_value(tl.KEY_A, vertices), left=(1, 33))
        self.start(page)
        before = self.state(self.page())
        self.assertIsNotNone(self.source.clear_lines_in_layer(self.doc, PAGE1, None, NOW))
        after = self.state(self.page())
        self.assertEqual(parse(self.page()).strokes, [])
        self.assertEqual((after[2], after[3]), (LAYER, [GROUP]))
        self.assertEqual(after[1], before[1])                               # anchor untouched
        self.assertTrue(self.source.undo(self.doc, PAGE1, NOW + 1))
        self.assertEqual(self.state(self.page()), before)

    def test_a_page_without_text_keeps_its_emptied_group_attached(self):
        plain = (1, 40)
        extra = (scene_tree(plain, LAYER) + tree_node(plain, "", True) + group_item(LAYER, (1, 41), plain)
                 + ta.line_block(plain, (1, 42), ta.pts(0.0, 60.0, 0.0)))
        self.start(w.blank_page(ta.TABLET) + extra)
        shown = lambda: sorted(tuple((p.x, p.y) for p in st.points) for st in parse(self.page()).strokes)  # noqa: E731
        before = shown()
        self.assertEqual(len(before), 1)
        self.assertIsNotNone(self.source.clear_lines_in_layer(self.doc, PAGE1, None, NOW))
        blocks = w.split(self.page())[1]
        self.assertEqual(w.tree_parents(blocks)[plain], LAYER)
        self.assertEqual(parse(self.page()).strokes, [])
        self.assertTrue(self.source.undo(self.doc, PAGE1, NOW + 1))
        self.assertEqual(shown(), before)
        self.assertEqual(w.tree_parents(w.split(self.page())[1])[plain], LAYER)

    def test_emptied_groups_finds_only_anchored_groups_left_with_nothing(self):
        page = group_page()
        cleared = s.clear_layer(page, layer=LAYER).page
        self.assertEqual(ra.emptied_groups(page, cleared, LAYER), [GROUP])
        self.assertEqual(ra.emptied_groups(page, page, LAYER), [])          # nothing was cleared
        self.assertEqual(ra.emptied_groups(cleared, cleared, LAYER), [])    # already empty before


# ------------------------------------------------------------------ 3. leftover clusters are Vertical groups

class LeftoverClusterTests(ta.Estimated):
    def test_a_leftover_cluster_over_text_becomes_its_own_vertical_group(self):
        loose_line = ta.bar(-400.0, -340.0, 255.0)                          # over the text line
        loose = w.new_block(w.BLOCK_LINE_ITEM, w.ItemHeader(LAYER, (1, 26), ZERO, ZERO, 0, loose_line.encode()).encode()).encode()
        page = ta.text_page(loose)
        blocks = w.split(page)[1]
        layout = ra.text_layout(blocks, ta.EST)
        leaf = ra.read_view(blocks, LAYER, layout).loose[0]
        # As a new stroke of its own it would be Bidirectional (decided from where it lies).
        self.assertEqual(ra.decide_kind(layout, [leaf.geo], 0), (ra.BIDIRECTIONAL, 0.0))
        placed = ra.place(page, author=ta.TABLET, layer=LAYER, values=[ta.bar(480.0, 540.0, 275.0)])
        self.assertEqual(len(placed.nodes), 2)
        anchors = ta.anchors_of(placed.page)
        for node in placed.nodes:
            self.assertEqual(anchors[node].kind, ra.VERTICAL)
            self.assertAlmostEqual(anchors[node].threshold, 35.748032, places=5)
        self.assertEqual(rm_anchor.THRESHOLD, ra.THRESHOLD)
        # The cluster's stroke is in the second group, a clone of the loose one.
        [clone] = [x for x in ta.parents_of(placed.page)[placed.nodes[1]]]
        self.assertEqual(clone.line.move_id, (1, 26))

    def test_a_glyph_range_near_a_new_stroke_is_not_clustered_or_absorbed(self):
        # A highlight (kind 1, block 0x03) lying right where the new stroke goes: 3.29's
        # clustering (0x140a58e00) skips kind 1, so it stays loose on the layer, untouched.
        glyph = th.glyph_block((1, 26), th.glyph_value([(480.0, 240.0, 60.0, 30.0)]))
        page = ta.text_page(glyph)
        self.assertEqual(th.live_glyphs(page), [(1, 26)])
        placed = ra.place(page, author=ta.TABLET, layer=LAYER, values=[ta.bar(480.0, 540.0, 255.0)])
        self.assertEqual(len(placed.nodes), 1)                              # the new stroke's group only
        self.assertEqual(placed.clones, [])                                 # nothing absorbed or cloned
        self.assertEqual(th.live_glyphs(placed.page), [(1, 26)])            # still live, same id
        self.assertIn(glyph, [b.encode() for b in w.split(placed.page)[1]])     # byte for byte as it was
        self.assertEqual(list(ta.parents_of(placed.page)), [placed.nodes[0]])   # the only stroke is the new one


if __name__ == "__main__":
    unittest.main()
