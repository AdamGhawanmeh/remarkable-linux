#!/usr/bin/env python3
"""The safety net of the page writer (src/viewer/rm_writer.py): run it over real pages.

    client/.venv/bin/python client/tools/rm_roundtrip.py [directory] [--jobs N]

--jobs N checks the pages in N worker processes (default: the CPU count, at most 6; 1 runs
in this process); the counts and the exit status are the same for any N. Files are only
read.

For every v6 page under the directory (default: the library cache) it checks that
  - the page splits into blocks and joins back to the same bytes;
  - each block the writer can encode (item headers, authors, images table, image
    values) re-encodes to the bytes it was read from;
  - the writer understands every block (finds all its ids), and the blocks are in the
    order it assumes: authors, migration, stats, scene info, [images table], tree
    moves, [root text], tree nodes, then the items sorted by parent and id;
  - replaying each node's items gives a sequence in which every item is followed by
    the right neighbour it stores (pages with one author);
  - adding an image leaves every existing block untouched, and the result parses with
    one image more and the same strokes;
  - moving, then deleting, each image of the page gives the corners asked for, then
    no such image, and nothing else changes;
  - undoing the move (the moved item deleted, the old one put back under a new id right
    after itself) gives the old corners at the old place among the layer's items, the
    moveId naming the first item, and changes nothing else.
  - the typed text (RootText) re-encodes to its bytes (viewer.rm_text), its stats match
    PageStats (textChars = UTF-16 length + 1, textLines = paragraphs), and typing,
    deleting, styling a paragraph and making a word bold through rm_text.edit_text
    gives the text asked for, changes only the text and stats blocks (and authors),
    and reads back the same; a page with no text gets a box where the app puts one.
  - every stroke's value re-encodes to its bytes (viewer.rm_stroke.LineValue), and a
    stroke drawn on the page (pages without typed text) leaves every block as it is
    and comes back as drawn, on top of the current layer;
  - the page's deleted runs are what deleting does: with a live stroke put back for
    every deleted id, deleting them again in any order gives the page's own runs
    (pages without image items);
  - an eraser taken across the middle of the page deletes what it touches, leaves the
    other strokes as they are, and puts pieces in place that are the strokes' own
    points between the cuts, none of them inside the eraser.
It prints counts only, nothing of the pages' content. Exit status 1 if anything failed.
"""

from __future__ import annotations

import argparse
import os
import random
import re
import struct
import sys
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from viewer import rm_parser, rm_stroke, rm_text, rm_writer as w  # noqa: E402

def f32(x: float) -> float:
    """x rounded to float32, as the writer stores image vertices."""
    return struct.unpack("<f", struct.pack("<f", x))[0]


ORDER = re.compile(r"^UCPSI?M+T?N+[GLXJ]*$")
LETTER = {0x09: "U", 0x00: "C", 0x0A: "P", 0x0D: "S", 0x0E: "I", 0x01: "M", 0x07: "T", 0x02: "N",
          0x04: "G", 0x05: "L", 0x08: "X", 0x0F: "J"}
AUTHOR = bytes(range(16))
KEY = bytes(range(16, 32))
CORNERS = [(-100.0, 100.0, 0.0, 0.0), (100.0, 100.0, 1.0, 0.0), (100.0, 300.0, 1.0, 1.0), (-100.0, 300.0, 0.0, 1.0)]


def rights_hold(blocks: list[w.Block], stats: Counter) -> None:
    """Replay as rm_writer.sequence does, checking at each insertion that the item
    lands directly before the right neighbour it stores."""
    by_parent: dict[tuple, list] = {}
    for block in blocks:
        if block.type in w.ITEM_BLOCKS:
            item = w.decode_item(block.payload)
            by_parent.setdefault(item.parent, []).append(item)
    for items in by_parent.values():
        after: dict[tuple, tuple] = {}
        for item in sorted(items, key=lambda i: w.id_key(i.item)):
            stats["right neighbours"] += 1
            if after.get(item.left, w.ZERO_ID) != item.right:
                stats["right neighbours: WRONG"] += 1
            left = item.left
            for n in range(max(item.deleted_length, 1)):
                this = (item.item[0], item.item[1] + n)
                after[this], after[left] = after.get(left, w.ZERO_ID), this
                left = this


def check_text(data: bytes, blocks: list[w.Block], stats: Counter) -> None:
    texts = [b for b in blocks if b.type == w.BLOCK_ROOT_TEXT]
    page_stats = [b for b in blocks if b.type == w.BLOCK_PAGE_STATS]
    if texts:
        stats["text blocks"] += 1
        root = rm_parser.decode_root_text(texts[0].payload)
        if rm_text.encode_root_text(root) != texts[0].payload:
            stats["text re-encoding: WRONG"] += 1
        doc = rm_text.page_text(data)
        if doc.encode() != texts[0].payload:
            stats["text through the document: WRONG"] += 1
        counted = [v for _, _, v in w.read_values(page_stats[0].payload)][2:4] if page_stats else []
        if [int.from_bytes(v, "little") for v in counted] != list(doc.stats()):
            stats["text stats: WRONG"] += 1
    original = rm_parser.parse(data)
    old_text = original.text.text if original.text else None

    def change(doc, clock):
        at = doc.length
        doc.insert(at, "\nA bold word", clock)
        doc.format(at + 3, 4, rm_text.BOLD, clock)
        doc.set_style(len(doc.paragraph_keys()) - 1, rm_parser.ParagraphStyle.BULLETPOINT, clock)
        doc.delete(at + 7, 1)

    try:
        edited = rm_text.edit_text(data, author=AUTHOR, change=change)
    except rm_parser.RmParseError as e:
        stats[f"text edit refused: {re.sub(r'[0-9]+', 'N', str(e))}"] += 1
        return
    stats["text edits"] += 1
    after = rm_parser.parse(edited)
    _, new_blocks = w.split(edited)
    kept = (w.BLOCK_AUTHORS, w.BLOCK_ROOT_TEXT, w.BLOCK_PAGE_STATS)
    same = [b.encode() for b in blocks if b.type not in kept] == [b.encode() for b in new_blocks if b.type not in kept]
    last = after.text.paragraphs[-1] if after.text else None
    want = ("" if old_text is None else old_text) + "\nA boldword" if old_text is not None else "\nA boldword"
    ok = (same and after.text is not None and after.text.text == want
          and last.style == rm_parser.ParagraphStyle.BULLETPOINT
          and [(s.text, s.bold) for s in last.spans] == [("A ", False), ("bold", True), ("word", False)]
          and len(after.strokes) == len(original.strokes)
          and ORDER.match("".join(LETTER.get(b.type, "?") for b in new_blocks))
          and rm_text.page_text(edited).encode() == [b for b in new_blocks if b.type == w.BLOCK_ROOT_TEXT][0].payload)
    if ok:
        counted = [int.from_bytes(v, "little") for _, _, v in
                   w.read_values([b for b in new_blocks if b.type == w.BLOCK_PAGE_STATS][0].payload)]
        ok = counted[2:4] == list(rm_text.page_text(edited).stats()) and counted[:2] + counted[4:] == \
            [int.from_bytes(v, "little") for _, _, v in w.read_values(page_stats[0].payload)][:2] + \
            [int.from_bytes(v, "little") for _, _, v in w.read_values(page_stats[0].payload)][4:]
    if not ok:
        stats["text edit: WRONG"] += 1


def _items(blocks: list[w.Block]) -> list[tuple[w.Block, w.ItemHeader]]:
    return [(b, w.decode_item(b.payload)) for b in blocks if b.type in w.ITEM_BLOCKS]


def _order_ok(blocks: list[w.Block]) -> bool:
    keys = [(w.id_key(i.parent), w.id_key(i.item)) for _, i in _items(blocks)]
    return keys == sorted(keys) and bool(ORDER.match("".join(LETTER.get(b.type, "?") for b in blocks)))


def check_strokes(data: bytes, blocks: list[w.Block], stats: Counter) -> None:
    """The stroke engine (viewer.rm_stroke) on a real page."""
    header = data[:rm_parser.HEADER_LENGTH]
    live: dict[tuple, tuple[w.ItemHeader, rm_stroke.LineValue]] = {}
    for block, item in _items(blocks):
        if block.type == w.BLOCK_LINE_ITEM and item.value is not None:
            stats["line values"] += 1
            try:
                line = rm_stroke.decode_line_value(item.value)
            except rm_parser.RmParseError:
                stats["line value: WRONG"] += 1
                continue
            if rm_stroke.pack_points(line.unpacked()) != line.points:
                stats["line points: WRONG"] += 1
            live[item.item] = (item, line)

    # The deleted runs, made again by deleting.
    gone = [(b, i) for b, i in _items(blocks) if i.value is None and i.deleted_length
            and b.type in (w.BLOCK_LINE_ITEM, w.BLOCK_TOMBSTONE)]
    if gone and not any(b.type == w.BLOCK_IMAGE_ITEM for b in blocks):
        dummy = rm_stroke.new_line(rm_stroke.FINELINER_V2, 0, 2.0, [rm_stroke.Point(0.0, 0.0, 0, 16, 0, 0)] * 2).encode()
        runs = {id(b) for b, _ in gone}
        back, ids = [b for b in blocks if id(b) not in runs], []
        for _, item in gone:
            left = item.left
            for n in range(item.deleted_length):
                this = (item.item[0], item.item[1] + n)
                back.append(w.new_block(w.BLOCK_LINE_ITEM, w.ItemHeader(item.parent, this, left, item.right, 0, dummy).encode()))
                ids.append(this)
                left = this
        first = next(n for n, b in enumerate(back) if b.type in w.ITEM_BLOCKS)
        back[first:] = sorted(back[first:], key=lambda b: (w.id_key(w.decode_item(b.payload).parent),
                                                           w.id_key(w.decode_item(b.payload).item)))
        random.Random(len(ids)).shuffle(ids)
        try:
            again = w.split(rm_stroke.delete_strokes(w.join(header, back), ids))[1]
        except (rm_parser.RmParseError, ValueError) as e:
            stats[f"deleting refused: {re.sub(r'[0-9]+', 'N', str(e))}"] += 1
        else:
            stats["pages whose deleted runs were made again"] += 1
            stats["deleted ids made again"] += len(ids)
            want = sorted((i.parent, i.item, i.left, i.right, i.deleted_length) for _, i in gone)
            have = sorted((i.parent, i.item, i.left, i.right, i.deleted_length) for b, i in _items(again)
                          if i.value is None and i.deleted_length and b.type == w.BLOCK_LINE_ITEM)
            if want != have or len(again) != len(blocks):
                stats["deleted runs made again: WRONG"] += 1

    if rm_stroke.has_text(blocks):
        stats["pages with typed text (no drawing yet)"] += 1
        return
    # A stroke drawn on the page.
    drawn = rm_stroke.draw([(-200.0 + 7.3 * n, 300.0 + 40.0 * ((n * 37) % 11) / 11) for n in range(40)],
                           rm_stroke.BALLPOINT_V2, 0, rm_stroke.MEDIUM)
    try:
        page = rm_stroke.append_stroke(data, author=AUTHOR, line=drawn)
    except (rm_parser.RmParseError, ValueError) as e:
        stats[f"drawing refused: {re.sub(r'[0-9]+', 'N', str(e))}"] += 1
        return
    stats["strokes drawn"] += 1
    new_blocks = w.split(page)[1]
    added = list((Counter(b.encode() for b in new_blocks[1:]) - Counter(b.encode() for b in blocks[1:])).elements())
    item = w.decode_item(added[0][8:]) if len(added) == 1 else None
    layer = w.current_layer(blocks)
    if (item is None or len(new_blocks) != len(blocks) + 1 or item.parent != layer or item.right != w.ZERO_ID
            or item.value != drawn.encode() or w.sequence(new_blocks, layer)[-1][0] != item.item
            or w.highest_counter(new_blocks) != item.item[1] or not _order_ok(new_blocks)
            or len(rm_parser.parse(page).strokes) != len(live) + 1):
        stats["drawing: WRONG"] += 1

    # An eraser across the middle of the page's ink.
    mine = [(i, l) for i, l in live.values() if i.parent == layer]
    if not mine:
        return
    middle = mine[len(mine) // 2][1].unpacked()
    at = middle[len(middle) // 2]
    eraser = rm_stroke.eraser_line([(at.x - 30.3, at.y - 9.7), (at.x + 0.4, at.y + 0.2), (at.x + 31.1, at.y + 8.9)])
    try:
        erased = rm_stroke.erase(data, author=AUTHOR, eraser=eraser)
    except (rm_parser.RmParseError, ValueError) as e:
        stats[f"erasing refused: {re.sub(r'[0-9]+', 'N', str(e))}"] += 1
        return
    stats["erasures"] += 1
    stats["strokes an eraser deleted"] += len(erased.deleted)
    stats["pieces an eraser left"] += len(erased.made)
    outline = rm_stroke.eraser_outline(eraser)
    after = w.split(erased.page)[1]
    now = {i.item: (b, i) for b, i in _items(after)}
    ok = _order_ok(after) and len(set(erased.made)) == len(erased.made) and w.join(header, after) == erased.page
    old_blocks = {i.item: b for b, i in _items(blocks)}
    for item_id, (item, line) in live.items():
        if item_id in erased.deleted:
            continue
        ok = ok and item_id in now and now[item_id][0].encode() == old_blocks[item_id].encode()
    for item_id, ids in zip(erased.deleted, erased.pieces):
        whole = live[item_id][1]
        points = whole.unpacked()
        ok = ok and (item_id not in now or now[item_id][1].value is None)     # its own block, or part of a run
        length, left = whole.starting_length, item_id
        for piece_id in ids:
            block, piece_item = now[piece_id]
            piece = rm_stroke.decode_line_value(piece_item.value)
            made = piece.unpacked()
            inner = made[1:-1]
            starts = [n for n in range(len(points) - len(inner) + 1) if points[n:n + len(inner)] == inner] if inner else [0]
            ok = (ok and piece_item.left == left and (piece.tool, piece.color, piece.thickness_scale, piece.argb)
                  == (whole.tool, whole.color, whole.thickness_scale, whole.argb) and len(made) >= 2 and bool(starts)
                  and piece.starting_length >= length and piece.timestamp == (0, 1) and piece.move_id is None
                  and not any(outline.contains(p.x, p.y) for p in inner))
            length, left = piece.starting_length, piece_id
    if len(w.decode_authors(after[0].payload)) == 1 and len(w.decode_authors(blocks[0].payload)) == 1:
        problems: Counter = Counter()
        rights_hold(after, problems)
        ok = ok and not any("WRONG" in name for name in problems)
    try:
        ok = ok and len(rm_parser.parse(erased.page).strokes) == len(live) - len(erased.deleted) + len(erased.made)
    except rm_parser.RmParseError:
        ok = False
    if not ok:
        stats["erasing: WRONG"] += 1


def check(data: bytes, stats: Counter, skeleton: dict[bytes, str]) -> None:
    header, blocks = w.split(data)
    stats["pages"] += 1
    stats["blocks"] += len(blocks)
    if w.join(header, blocks) != data:
        stats["join: WRONG"] += 1
    if not ORDER.match("".join(LETTER.get(b.type, "?") for b in blocks)):
        stats["block order: WRONG"] += 1
    keys = []
    for block in blocks:
        if w.BLOCK_VERSIONS.get(block.type) != (block.min_version, block.version):
            stats[f"versions of block {block.type:#x}: WRONG"] += 1
        name = skeleton.get(block.encode())
        if name:
            stats[f"blank page's {name} found in real pages"] += 1
        try:
            w.block_ids(block)
        except (rm_parser.RmParseError, KeyError, IndexError, ValueError) as e:
            stats[f"ids of block {block.type:#x}: NOT UNDERSTOOD ({e})"] += 1
        again = None
        if block.type in w.ITEM_BLOCKS:
            item = w.decode_item(block.payload)
            keys.append((w.id_key(item.parent), w.id_key(item.item)))
            again = item.encode()
            if block.type == w.BLOCK_IMAGE_ITEM and item.value is not None:
                stats["image values"] += 1
                if w.decode_image_value(item.value).encode() != item.value:
                    stats["image value: WRONG"] += 1
        elif block.type == w.BLOCK_AUTHORS:
            authors = w.decode_authors(block.payload)
            stats[f"pages with {len(authors)} authors"] += 1
            again = w.encode_authors(authors)
        elif block.type == w.BLOCK_IMAGES_TABLE:
            entries = w.decode_images_table(block.payload)
            stats["images table entries"] += len(entries)
            again = w.encode_images_table(entries)
        if again is not None:
            stats[f"re-encoded blocks {block.type:#x}"] += 1
            if again != block.payload:
                stats[f"re-encoding block {block.type:#x}: WRONG"] += 1
    if keys != sorted(keys):
        stats["item order: WRONG"] += 1
    single = len(w.decode_authors(blocks[0].payload)) == 1
    if single:
        rights_hold(blocks, stats)

    check_text(data, blocks, stats)
    check_strokes(data, blocks, stats)

    try:
        before = rm_parser.parse(data)
        edited = w.append_image(data, author=AUTHOR, key=KEY, file_name="x.png", vertices=CORNERS)
    except rm_parser.RmParseError as e:
        stats[f"append refused: {re.sub(r'[0-9]+', 'N', str(e))}"] += 1
        return
    stats["appends"] += 1
    after = rm_parser.parse(edited)
    _, new_blocks = w.split(edited)
    old = Counter(b.encode() for b in blocks[1:] if b.type != w.BLOCK_IMAGES_TABLE)
    new = Counter(b.encode() for b in new_blocks[1:] if b.type != w.BLOCK_IMAGES_TABLE)
    added = list((new - old).elements())
    item = w.decode_item(added[0][8:]) if len(added) == 1 else None
    ok = (not old - new and item is not None and item.item[1] > item.left[1] and item.right == w.ZERO_ID
          and len(after.placed_images) == len(before.placed_images) + 1
          and len(after.strokes) == len(before.strokes)
          and [layer.name for layer in after.layers] == [layer.name for layer in before.layers]
          and ORDER.match("".join(LETTER.get(b.type, "?") for b in new_blocks))
          and w.highest_counter(new_blocks) == item.item[1]
          and w.sequence(new_blocks, item.parent)[-1][0] == item.item)
    if ok:
        keys = [(w.id_key(i.parent), w.id_key(i.item)) for i in (w.decode_item(b.payload) for b in new_blocks
                                                                 if b.type in w.ITEM_BLOCKS)]
        ok = keys == sorted(keys)
    if not ok:
        stats["append: WRONG"] += 1

    # Moving and deleting each image of the page (the tablet's, and the one just added).
    for key in (e.key for b in new_blocks if b.type == w.BLOCK_IMAGES_TABLE for e in w.decode_images_table(b.payload)):
        index = w.live_image(new_blocks, key)
        if index is None:
            continue
        old_value = w.decode_image_value(w.decode_item(new_blocks[index].payload).value)
        corners = [(x + 7, y - 3, u, v) for x, y, u, v in old_value.vertices]
        try:
            moved = w.transform_image(edited, author=AUTHOR, key=key, vertices=corners)
            deleted, gone = w.delete_image(moved, author=AUTHOR, key=key)
        except (rm_parser.RmParseError, ValueError) as e:
            stats[f"move/delete refused: {re.sub(r'[0-9]+', 'N', str(e))}"] += 1
            continue
        stats["moves and deletes"] += 1
        # Undo of the move, as the app's undo does it.
        try:
            old_id = w.decode_item(new_blocks[index].payload).item
            undone, _ = w.delete_image(moved, author=AUTHOR, key=key, prune=False)
            undone = w.restore_image(undone, author=AUTHOR, item=old_id, value=old_value)
        except (rm_parser.RmParseError, ValueError) as e:
            stats[f"undo refused: {re.sub(r'[0-9]+', 'N', str(e))}"] += 1
        else:
            stats["undone moves"] += 1
            back = [i for i in rm_parser.parse(undone).placed_images if i.image_ref == key]
            undone_blocks = w.split(undone)[1]
            restored = w.decode_item(undone_blocks[w.live_image(undone_blocks, key)].payload)
            first = old_value.move_id if old_value.move_id not in (None, w.ZERO_ID) else old_id
            where = lambda scene: [[n for n, i in enumerate(l.items()) if getattr(i, "image_ref", None) == key]
                                   for l in scene.layers]
            if (len(back) != 1 or back[0].vertices != after.placed_images[[i.image_ref for i in after.placed_images].index(key)].vertices
                    or where(rm_parser.parse(undone)) != where(after) or restored.left != old_id
                    or w.decode_image_value(restored.value).move_id != first
                    or w.join(*w.split(undone)) != undone
                    or not ORDER.match("".join(LETTER.get(b.type, "?") for b in undone_blocks))):
                stats["undo: WRONG"] += 1
        after_move, after_delete = rm_parser.parse(moved), rm_parser.parse(deleted)
        shown = [i for i in after_move.placed_images if i.image_ref == key]
        if (len(shown) != 1 or [tuple(v) for v in shown[0].vertices] != [tuple(f32(float(c)) for c in corner) for corner in corners]
                or len(after_move.placed_images) != len(after.placed_images)
                or len(after_move.strokes) != len(before.strokes)
                or any(i.image_ref == key for i in after_delete.placed_images)
                or len(after_delete.placed_images) != len(after.placed_images) - 1
                or gone is None or not ORDER.match("".join(LETTER.get(b.type, "?") for b in w.split(deleted)[1]))):
            stats["move/delete: WRONG"] += 1


def build_skeleton() -> dict[bytes, str]:
    _, blank = w.split(w.blank_page(AUTHOR))
    names = ["authors", "migration", "page stats", "scene info", "tree move", "root node", "layer node", "layer group item"]
    return {b.encode(): n for b, n in zip(blank, names) if n != "authors"}


def check_path(path: Path, stats: Counter, skeleton: dict[bytes, str]) -> None:
    """Check one file if it is a v6 page (read-only)."""
    with path.open("rb") as f:
        if f.read(len(w.V6_HEADER)) != w.V6_HEADER:
            return
    try:
        with path.open("rb") as f:
            data = f.read()
        check(data, stats, skeleton)
    except Exception as e:  # noqa: BLE001 - a page that breaks the checker is a finding
        stats[f"page: FAILED ({type(e).__name__}: {re.sub(r'[0-9]+', 'N', str(e))[:80]})"] += 1


_SKELETON: dict[bytes, str] = {}


def _init_worker() -> None:
    _SKELETON.update(build_skeleton())


def _check_batch(paths: list[Path]) -> Counter:
    stats: Counter = Counter()
    for path in paths:
        check_path(path, stats, _SKELETON)
    return stats


def main() -> int:
    ap = argparse.ArgumentParser(description="Round-trip every cached v6 page through the page writer.")
    ap.add_argument("root", nargs="?", type=Path, default=Path.home() / ".cache" / "remarkable-linux" / "blobs",
                    help="directory of pages (default: the library cache)")
    ap.add_argument("--jobs", type=int, default=min(6, os.cpu_count() or 1),
                    help="worker processes (default: min(6, CPUs); 1 runs in this process)")
    args = ap.parse_args()
    jobs = max(1, args.jobs)
    started = time.monotonic()
    paths = sorted(p for p in args.root.rglob("*") if p.is_file())
    stats: Counter = Counter()
    if jobs == 1:
        skeleton = build_skeleton()
        for path in paths:
            check_path(path, stats, skeleton)
    else:
        batches = [paths[n:n + 50] for n in range(0, len(paths), 50)]
        with ProcessPoolExecutor(max_workers=jobs, initializer=_init_worker) as pool:
            for part in pool.map(_check_batch, batches):
                stats.update(part)
    for name, count in sorted(stats.items()):
        print(f"{count:>9}  {name}")
    bad = sum(c for n, c in stats.items() if any(word in n for word in ("WRONG", "FAILED", "NOT UNDERSTOOD")))
    print("ok" if not bad else f"{bad} problems")
    print(f"{time.monotonic() - started:.1f}s with {jobs} job{'s' if jobs != 1 else ''}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
