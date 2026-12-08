"""3.29's strokev2 Shader (tool 23) and v2 pencils (13, 14): the P3 / P4 parity fixes
(viewer/brushes.py, viewer/renderer.py). Shader: coverage = min(1, op + 0.3 p) x 255 per
pixel centre, combined as a maximum, no edge antialiasing, an opaque colour, round joins
and caps, one point draws nothing. Pencils: the noise lattice is anchored at the page
origin in device pixels (it does not scale with the zoom), round joins and caps, no dot
for a one-point stroke. The NumPy pixel loops are compared bit for bit with scalar
references. Plus the eager QFont.Weight touch. Synthetic data only.

Run: python3 -m unittest discover -s client/tests -p 'test_*offline.py'
"""

from __future__ import annotations

import math
import os
import random
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / "src"), str(HERE)]

from PySide6.QtGui import QImage, QPainter
from PySide6.QtWidgets import QApplication

app = QApplication.instance() or QApplication([])

from viewer import brushes, renderer
from viewer.rm_parser import Color, Layer, PageScene, Point, Stroke, Tool

WHITE = 0xFFFFFFFF
BLUE = 0xFF304AE0
BLUE_PREMUL = (255, 0x30, 0x4A, 0xE0)           # premultiplied (A, R, G, B) of an opaque blue


def pixels(image: QImage) -> memoryview:
    return memoryview(image.constBits()).cast("B").cast("I")


def scene_of(tool: Tool, points: list[Point], color: Color = Color.BLUE) -> PageScene:
    return PageScene(version=5, layers=[Layer(strokes=[Stroke(tool=tool, color=color, points=points)])])


def line_points(width: float = 20.0, pressure: float = 1.0, speed: float = 0.0) -> list[Point]:
    return [Point(100, 100, speed=speed, width=width, pressure=pressure),
            Point(300, 100, speed=speed, width=width, pressure=pressure)]


def white_page(w: int = 400, h: int = 200) -> QImage:
    image = QImage(w, h, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(0xFFFFFFFF)
    return image


def painted(scene: PageScene, image: QImage, transform=None) -> QImage:
    painter = QPainter(image)
    try:
        if transform is not None:
            transform(painter)
        renderer.paint(painter, scene)
    finally:
        painter.end()
    return image


def coverage_of(points):
    rect = brushes.shader_rect(points)
    return rect, brushes.shader_coverage(points, rect)


def at(rect, data, x: int, y: int) -> int:
    rx, ry, rw, _ = rect
    return data[(y - ry) * rw + (x - rx)]


def random_stroke(seed: int, count: int, pencil: bool):
    """Seeded synthetic points: (x, y, half, pressure) for a pencil, (x, y, half, op,
    pressure) for the Shader; with a repeated point and a half-width at most 2 in them."""
    rng = random.Random(seed)
    out = []
    for n in range(count):
        x, y = rng.uniform(15, 75), rng.uniform(15, 55)
        half = rng.choice([1.5, rng.uniform(2.5, 6.5), rng.uniform(2.5, 6.5)])
        pressure = rng.random()
        out.append((x, y, half, pressure) if pencil else (x, y, half, rng.uniform(0.8, 1.0), pressure))
        if n == 2:
            out.append(out[-1])                  # a repeated identical point is skipped
    return out


# ------------------------------------------------------------------ scalar references

def distinct(points):
    out = []
    for p in points:
        if out and p[0] == out[-1][0] and p[1] == out[-1][1]:
            continue
        out.append(p)
    return out


def shader_reference(points, rect) -> bytes:
    rx, ry, rw, rh = rect
    pts = distinct(points)
    out = bytearray(rw * rh)
    if len(pts) < 2:
        return bytes(out)
    for j in range(rh):
        for i in range(rw):
            cx, cy = rx + i + 0.5, ry + j + 0.5
            best = 0
            for p, q in zip(pts, pts[1:]):
                dx, dy = q[0] - p[0], q[1] - p[1]
                length = math.hypot(dx, dy)
                tx, ty = dx / length, dy / length
                nx, ny = -ty, tx
                ex, ey = cx - p[0], cy - p[1]
                s = ex * tx + ey * ty
                v = ex * nx + ey * ny
                t = min(1.0, max(0.0, s / length))
                half = p[2] + (q[2] - p[2]) * t
                if 0 <= s <= length and abs(v) <= half:
                    op = p[3] + (q[3] - p[3]) * t
                    pr = p[4] + (q[4] - p[4]) * t
                    best = max(best, brushes.shader_value(op, pr))
            for p in pts:
                ex, ey = cx - p[0], cy - p[1]
                if ex * ex + ey * ey <= p[2] * p[2]:
                    best = max(best, brushes.shader_value(p[3], p[4]))
            out[j * rw + i] = best
    return bytes(out)


def pencil_reference(points, rect, origin) -> set:
    """The (x, y) pixels the pencil sets in `rect` (scalar pencil_hit per pixel)."""
    rx, ry, rw, rh = rect
    pts = distinct(points)
    ox, oy = origin
    d0, d1 = brushes.PENCIL_DENSITY
    arcs, normals = [0.0], []
    for p, q in zip(pts, pts[1:]):
        dx, dy = q[0] - p[0], q[1] - p[1]
        length = math.hypot(dx, dy)
        tx, ty = dx / length, dy / length
        normals.append((-ty, tx))
        arcs.append(arcs[-1] + length)
    hits = set()
    for j in range(rh):
        for i in range(rw):
            X, Y = rx + i, ry + j
            cx, cy = X + 0.5, Y + 0.5
            hit = False
            for k, (p, q) in enumerate(zip(pts, pts[1:])):
                dx, dy = q[0] - p[0], q[1] - p[1]
                length = math.hypot(dx, dy)
                tx, ty = dx / length, dy / length
                nx, ny = normals[k]
                ex, ey = cx - p[0], cy - p[1]
                s = ex * tx + ey * ty
                v = ex * nx + ey * ny
                t = min(1.0, max(0.0, s / length))
                half = p[2] + (q[2] - p[2]) * t
                if 0 <= s <= length and abs(v) <= half:
                    density = d0 + d1 * (p[3] + (q[3] - p[3]) * t)
                    if brushes.pencil_hit(arcs[k] + s, v, X - ox, Y - oy, density, half):
                        hit = True
            for k, p in enumerate(pts):
                ex, ey = cx - p[0], cy - p[1]
                sq = ex * ex + ey * ey
                if sq <= p[2] * p[2]:
                    nx, ny = normals[k - 1 if k > 0 else 0]
                    dist = math.sqrt(sq)
                    v = -dist if ex * nx + ey * ny < 0 else dist
                    if brushes.pencil_hit(arcs[k], v, X - ox, Y - oy, d0 + d1 * p[3], float(p[2])):
                        hit = True
            if hit:
                hits.add((X, Y))
    return hits


def image_hits(made) -> set:
    image, x0, y0 = made
    pix = pixels(image)
    w = image.width()
    return {(x0 + n % w, y0 + n // w) for n, v in enumerate(pix) if v}


def all_hit():
    """Every covered pixel is set (the grain out of the way: the shape alone)."""
    return mock.patch.object(brushes, "_pencil_hit_array", lambda np, u, v, x, y, d, h: np.ones(u.shape, dtype=bool))


# ------------------------------------------------------------------ Shader

class ShaderCoverageTests(unittest.TestCase):
    A, B = (20.0, 20.0), (60.0, 20.0)

    def points(self, op=0.8, pressure=0.5, half=5.0):
        return [(*self.A, half, op, pressure), (*self.B, half, op, pressure)]

    def test_interior_pixels_take_min_1_op_plus_0_3_p_times_255(self):
        for op, pressure, want in ((0.8, 0.5, 242), (0.8, 0.0, 204), (0.8, 1.0, 255), (1.0, 0.0, 255), (0.9, 0.2, 245)):
            rect, data = coverage_of(self.points(op, pressure))
            self.assertEqual(at(rect, data, 40, 20), want, (op, pressure))
            self.assertEqual(at(rect, data, 40, 22), want)
            self.assertEqual(brushes.shader_value(op, pressure), want)

    def test_there_is_no_edge_antialiasing(self):
        rect, data = coverage_of(self.points(0.8, 0.5))
        self.assertEqual(set(data), {0, 242})                    # a pixel is in or out by its centre
        slanted = [(10.0, 10.0, 6.0, 0.8, 0.5), (70.0, 45.0, 6.0, 0.8, 0.5)]
        rect, data = coverage_of(slanted)
        self.assertEqual(set(data), {0, 242})

    def test_the_edge_is_by_centre_both_sides(self):
        rect, data = coverage_of(self.points(half=5.0))
        self.assertEqual(at(rect, data, 40, 15), 242)            # centre 15.5, 4.5 above the axis
        self.assertEqual(at(rect, data, 40, 14), 0)              # 5.5 above
        self.assertEqual(at(rect, data, 40, 24), 242)
        self.assertEqual(at(rect, data, 40, 25), 0)

    def test_overlapping_segments_take_the_maximum_not_the_sum(self):
        out_and_back = [(20.0, 20.0, 5.0, 0.8, 0.0), (60.0, 20.0, 5.0, 0.8, 0.0), (30.0, 20.0, 5.0, 0.8, 0.0)]
        rect, data = coverage_of(out_and_back)
        self.assertEqual(at(rect, data, 40, 20), 204)            # covered twice: still 204, not 255 / 408
        self.assertEqual(at(rect, data, 25, 20), 204)
        # a lighter pass over a heavier one leaves the heavier
        mixed = [(20.0, 20.0, 5.0, 1.0, 1.0), (60.0, 20.0, 5.0, 1.0, 1.0), (60.0, 20.0, 5.0, 0.8, 0.0),
                 (20.0, 20.0, 5.0, 0.8, 0.0)]
        rect, data = coverage_of(mixed)
        self.assertEqual(at(rect, data, 40, 20), 255)

    def test_op_and_pressure_interpolate_along_the_segment(self):
        pts = [(20.0, 20.0, 5.0, 0.8, 0.0), (100.0, 20.0, 5.0, 1.0, 0.0)]
        rect, data = coverage_of(pts)
        near, far = at(rect, data, 30, 20), at(rect, data, 90, 20)
        self.assertLess(near, far)
        self.assertEqual(far, brushes.shader_value(0.8 + 0.2 * (90.5 - 20.0) / 80.0, 0.0))
        self.assertEqual(at(rect, data, 40, 15), at(rect, data, 40, 24))     # constant across the width

    def test_the_colour_is_opaque_and_not_scaled_by_the_opacity(self):
        pts = [(x, y, h, op, p) for x, y, h, op, p in self.points(0.8, 0.0)]
        image, x0, y0 = brushes.shader_image(pts, BLUE_PREMUL)
        got = pixels(image)[(20 - y0) * image.width() + (40 - x0)]
        self.assertEqual(got, brushes.shade_pixel(0, BLUE_PREMUL, 204, False))
        self.assertEqual(got >> 24, 204)                         # alpha = the coverage: colour alpha 255 x 204 / 255
        over_white = brushes.shade_pixel(WHITE, BLUE_PREMUL, 204, False)
        self.assertEqual(over_white, 0xFF596EE6)                 # (89, 110, 230): 255 - c (255 - C) / 255, C unscaled

    def test_a_sharp_turn_has_a_round_join(self):
        pts = [(10.0, 50.0, 6.0, 1.0, 1.0), (50.0, 50.0, 6.0, 1.0, 1.0), (50.0, 10.0, 6.0, 1.0, 1.0)]
        rect, data = coverage_of(pts)
        # centre (53.5, 53.5): 4.95 from the joint, outside both quads and past the bevel
        # triangle (50, 50) (50, 56) (56, 50), inside the round join's disc
        self.assertEqual(at(rect, data, 53, 53), 255)
        self.assertEqual(at(rect, data, 55, 55), 0)              # centre (55.5, 55.5): 7.8 away
        self.assertEqual(at(rect, data, 30, 50), 255)

    def test_the_ends_are_round_caps(self):
        pts = [(30.0, 30.0, 6.0, 1.0, 1.0), (70.0, 30.0, 6.0, 1.0, 1.0)]
        rect, data = coverage_of(pts)
        self.assertEqual(at(rect, data, 27, 30), 255)            # centre 27.5: 2.5 before the start
        self.assertEqual(at(rect, data, 24, 30), 255)            # 5.5 before: inside the radius 6
        self.assertEqual(at(rect, data, 23, 30), 0)              # 6.5 before: outside
        self.assertEqual(at(rect, data, 75, 30), 255)            # 5.5 past the end
        self.assertEqual(at(rect, data, 76, 30), 0)              # 6.5 past
        self.assertEqual(at(rect, data, 25, 25), 0)              # off the axis, outside the disc (corner)

    def test_a_single_point_draws_nothing(self):
        self.assertIsNone(brushes.shader_image([(30.0, 30.0, 6.0, 1.0, 1.0)], BLUE_PREMUL))
        self.assertIsNone(brushes.shader_image([(30.0, 30.0, 6.0, 1.0, 1.0)] * 3, BLUE_PREMUL))
        self.assertIsNone(brushes.shader_rect([(30.0, 30.0, 6.0, 1.0, 1.0)]))
        scene = scene_of(Tool.SHADING_MARKER, [Point(100, 100, width=20, pressure=1.0)])
        image = painted(scene, white_page())
        self.assertEqual({image.pixel(x, y) for x in range(80, 120) for y in range(80, 120)}, {WHITE})
        self.assertIsNone(renderer.stroke_raster(scene, scene.layers[0].strokes[0],
                                                 renderer.stroke_style(scene.layers[0].strokes[0])))

    def test_shader_points_carry_the_pressure(self):
        [out] = brushes.shader_points([(1.0, 2.0, 3.0, 0.0, 0.7)])
        self.assertEqual(out[:3], (1.0, 2.0, 3.0))
        self.assertAlmostEqual(out[3], brushes.shader_opacity(0.0), places=12)
        self.assertEqual(out[4], 0.7)


class ShaderRenderTests(unittest.TestCase):
    def test_pressure_reaches_the_coverage_through_the_renderer(self):
        light = painted(scene_of(Tool.SHADING_MARKER, line_points(speed=12.0, pressure=0.0)), white_page())
        full = painted(scene_of(Tool.SHADING_MARKER, line_points(speed=12.0, pressure=1.0)), white_page())
        self.assertEqual(light.pixel(200, 100), brushes_pixel(204))      # op 0.8, p 0
        self.assertEqual(full.pixel(200, 100), BLUE)                     # min(1, 0.8 + 0.3) = 1

    def test_a_slanted_stroke_has_no_antialiased_edge(self):
        points = [Point(60, 40, width=18, pressure=1.0), Point(300, 150, width=18, pressure=1.0)]
        image = painted(scene_of(Tool.SHADING_MARKER, points), white_page())
        seen = {image.pixel(x, y) for x in range(image.width()) for y in range(image.height())}
        self.assertEqual(seen, {WHITE, BLUE})


def brushes_pixel(coverage: int) -> int:
    """The ARGB32 value of BLUE multiplied over white at `coverage`."""
    return brushes.shade_pixel(WHITE, BLUE_PREMUL, coverage, False)


# ------------------------------------------------------------------ pencils

class PencilTests(unittest.TestCase):
    def straight(self, scale: float = 1.0, pressure: float = 0.5):
        return [(20.0 * scale, 30.0 * scale, 6.0 * scale, pressure), (80.0 * scale, 30.0 * scale, 6.0 * scale, pressure)]

    def test_the_default_origin_is_the_page_origin(self):
        pts = self.straight()
        made = brushes.pencil_image(pts, (0, 0, 0, 255))
        self.assertEqual(image_hits(made), image_hits(brushes.pencil_image(pts, (0, 0, 0, 255), origin=(0, 0))))
        self.assertNotEqual(image_hits(made), image_hits(brushes.pencil_image(pts, (0, 0, 0, 255), origin=(20, 30))))
        hits = image_hits(made)
        d = 35.0 + 165.0 * 0.5
        for X in range(30, 50):
            want = brushes.pencil_hit(X + 0.5 - 20.0, 0.5, X, 30, d, 6.0)        # x = X - 0: no first-point origin
            self.assertEqual((X, 30) in hits, want, X)

    def test_the_grain_stays_in_device_pixels_under_a_zoom(self):
        scene = scene_of(Tool.PENCIL_V2, line_points(width=8, pressure=0.5), Color.BLACK)
        [x0, y0, half, _, pressure] = renderer._raster_points(scene, scene.layers[0].strokes[0])[0]
        image = painted(scene, white_page(700, 300), lambda painter: painter.scale(2, 2))
        pix, w = pixels(image), image.width()
        dark = {n for n, v in enumerate(pix) if v == 0xFF000000}
        d = 35.0 + 165.0 * pressure
        Y = int(2 * y0)
        for X in range(int(2 * x0) + 40, int(2 * x0) + 70):
            want = brushes.pencil_hit(X + 0.5 - 2 * x0, Y + 0.5 - 2 * y0, X, Y, d, 2 * half)   # x = X: not X / 2
            self.assertEqual((Y * w + X) in dark, want, X)
        # the whole device mask is the one a stroke of doubled geometry makes at origin (0, 0)
        points = [(2 * x, 2 * y, 2 * h, p) for x, y, h, _, p in renderer._raster_points(scene, scene.layers[0].strokes[0])]
        self.assertEqual({(n % w, n // w) for n in dark}, image_hits(brushes.pencil_image(points, (0, 0, 0, 255), origin=(0, 0))))

    def test_the_grain_is_anchored_at_the_page_origin_under_a_pan(self):
        scene = scene_of(Tool.PENCIL_V2, line_points(width=8, pressure=0.5), Color.BLACK)
        pan = painted(scene, white_page(), lambda painter: painter.translate(30, 17))
        flat = painted(scene, white_page())
        shifted = {(n % 400 + 30, n // 400 + 17) for n, v in enumerate(pixels(flat)) if v == 0xFF000000}
        got = {(n % 400, n // 400) for n, v in enumerate(pixels(pan)) if v == 0xFF000000}
        self.assertTrue(got)
        self.assertEqual(got, shifted)                                    # the grain moved with the page

    def test_the_page_resolution_raster_uses_the_page_origin(self):
        scene = scene_of(Tool.PENCIL_V2, line_points(width=8, pressure=0.5), Color.BLACK)
        stroke = scene.layers[0].strokes[0]
        made = renderer.stroke_raster(scene, stroke, renderer.stroke_style(stroke))
        points = [(x, y, h, p) for x, y, h, _, p in renderer._raster_points(scene, stroke)]
        self.assertEqual(image_hits(made), image_hits(brushes.pencil_image(points, (0, 0, 0, 255), origin=(0, 0))))

    def test_a_single_point_draws_no_dot(self):
        self.assertIsNone(brushes.pencil_image([(30.0, 30.0, 6.0, 0.5)], (0, 0, 0, 255)))
        self.assertIsNone(brushes.pencil_image([(30.0, 30.0, 6.0, 0.5)] * 4, (0, 0, 0, 255)))
        scene = scene_of(Tool.PENCIL_V2, [Point(100, 100, width=20, pressure=1.0)], Color.BLACK)
        image = painted(scene, white_page())
        self.assertEqual({image.pixel(x, y) for x in range(80, 120) for y in range(80, 120)}, {WHITE})

    def test_the_ends_are_round_caps(self):
        pts = [(30.0, 30.0, 6.0, 1.0), (70.0, 30.0, 6.0, 1.0)]
        with all_hit():
            hits = image_hits(brushes.pencil_image(pts, (0, 0, 0, 255)))
        self.assertIn((27, 30), hits)
        self.assertIn((24, 30), hits)                            # centre 24.5: 5.5 before the start
        self.assertNotIn((23, 30), hits)                         # 6.5 before
        self.assertIn((75, 30), hits)
        self.assertNotIn((76, 30), hits)                         # 6.5 past
        self.assertNotIn((25, 25), hits)                         # a butt end would stop at x = 30; a square cap would reach here

    def test_a_sharp_turn_has_a_round_join(self):
        pts = [(10.0, 50.0, 6.0, 1.0), (50.0, 50.0, 6.0, 1.0), (50.0, 10.0, 6.0, 1.0)]
        with all_hit():
            hits = image_hits(brushes.pencil_image(pts, (0, 0, 0, 255)))
        self.assertIn((53, 53), hits)                           # inside the disc, outside both quads and the bevel
        self.assertNotIn((55, 55), hits)

    def test_grain_hits_occur_in_the_cap(self):
        pts = [(30.0, 30.0, 6.0, 1.0), (70.0, 30.0, 6.0, 1.0)]
        hits = image_hits(brushes.pencil_image(pts, (0, 0, 0, 255)))
        self.assertTrue(any(x < 30 for x, _ in hits))
        self.assertFalse(any(x < 24 for x, _ in hits))

    def test_a_clip_cuts_the_image_without_moving_the_grain(self):
        pts = random_stroke(5, 6, pencil=True)
        full = image_hits(brushes.pencil_image(pts, (0, 0, 0, 255), origin=(3.5, -2.25)))
        clip = (20, 18, 40, 30)
        cut = brushes.pencil_image(pts, (0, 0, 0, 255), origin=(3.5, -2.25), clip=clip)
        want = {(x, y) for x, y in full if 20 <= x < 60 and 18 <= y < 48}
        self.assertEqual(image_hits(cut), want)
        self.assertIsNone(brushes.pencil_image(pts, (0, 0, 0, 255), clip=(500, 500, 10, 10)))


# ------------------------------------------------------------------ vectorised == scalar

class VectorisedEqualsScalarTests(unittest.TestCase):
    def test_the_shader_coverage_is_bit_identical(self):
        for seed, count in ((1, 5), (2, 7), (3, 4), (4, 8)):
            pts = random_stroke(seed, count, pencil=False)
            rect = brushes.shader_rect(pts)
            self.assertEqual(brushes.shader_coverage(pts, rect), shader_reference(pts, rect), seed)
        pts = random_stroke(9, 6, pencil=False)
        rect = brushes.shader_rect(pts)
        clipped = (rect[0] + 7, rect[1] + 3, rect[2] - 15, rect[3] - 9)           # a clipped rect, as shade_into uses
        self.assertEqual(brushes.shader_coverage(pts, clipped), shader_reference(pts, clipped))

    def test_the_pencil_image_is_bit_identical(self):
        for seed, count, origin in ((1, 5, (0, 0)), (2, 7, (0, 0)), (3, 4, (13.25, -7.5)), (4, 8, (0.0, 0.0))):
            pts = random_stroke(seed, count, pencil=True)
            made = brushes.pencil_image(pts, (0, 0, 0, 255), origin=origin)
            rect = (made[1], made[2], made[0].width(), made[0].height())
            self.assertEqual(rect, brushes.shader_rect(pts, pad=1))
            self.assertEqual(image_hits(made), pencil_reference(pts, rect, origin), seed)

    def test_the_noise_arrays_equal_the_scalar_functions(self):
        import numpy as np

        rng = random.Random(11)
        a = np.array([rng.uniform(-600, 600) for _ in range(300)] + [0.0, 1.0, -1.0, 255.0, 256.0, -0.25, 0.5])
        b = np.array([rng.uniform(-600, 600) for _ in range(300)] + [0.0, 0.0, 3.0, 255.5, -256.0, 7.75, 0.5])
        got = brushes._value_noise_array(np, a, b)
        self.assertEqual(got.tolist(), [brushes.value_noise(float(x), float(y)) for x, y in zip(a, b)])
        u, v = a, b
        x, y = b[::-1].copy(), a[::-1].copy()
        got = brushes._pencil_noise_array(np, u, v, x, y)
        self.assertEqual(got.tolist(), [brushes.pencil_noise(float(p), float(q), float(r), float(s))
                                        for p, q, r, s in zip(u, v, x, y)])
        d = np.array([rng.uniform(35, 200) for _ in range(len(a))])
        h = np.array([rng.choice([0.0, 1.5, 2.0, rng.uniform(2.1, 9.0)]) for _ in range(len(a))])
        vv = np.array([rng.uniform(-1.0, 1.0) * hh for hh in h])
        got = brushes._pencil_density_array(np, d, h, vv)
        self.assertEqual(got.tolist(), [brushes.pencil_density(float(p), float(q), float(r)) for p, q, r in zip(d, h, vv)])

    def test_shade_region_equals_shade_pixel(self):
        rng = random.Random(5)
        w, h = 17, 9
        colors = [BLUE_PREMUL, (255, 255, 255, 255), (200, 40, 30, 20)]
        for color in colors:
            for normal_blend in (False, True):
                for dithered in (False, True):
                    image = QImage(w, h, QImage.Format.Format_ARGB32_Premultiplied)
                    image.fill(0)
                    pix = memoryview(image.bits()).cast("B").cast("I")
                    for n in range(w * h):
                        a = rng.choice([0, 255, rng.randrange(256)])
                        pix[n] = (a << 24) | (rng.randint(0, a) << 16) | (rng.randint(0, a) << 8) | rng.randint(0, a)
                    del pix
                    before = list(pixels(image))
                    coverage = bytes(rng.choice([0, 0, 1, 128, 204, 255, rng.randrange(256)]) for _ in range(w * h))
                    origin = (5, 250)
                    brushes.shade_region(image, coverage, color, origin=origin, dithered=dithered, normal_blend=normal_blend)
                    want = []
                    for n in range(w * h):
                        c = coverage[n]
                        if dithered:
                            c = brushes.dither(c, n % w + origin[0], n // w + origin[1])
                        want.append(brushes.shade_pixel(before[n], color, c, normal_blend))
                    self.assertEqual(list(pixels(image)), want, (color, normal_blend, dithered))


# ------------------------------------------------------------------ QFont.Weight

class FontWeightTests(unittest.TestCase):
    def test_a_worker_thread_resolves_qfont_weight_after_ensure_fonts(self):
        renderer.ensure_fonts()
        errors: list[BaseException] = []

        def work():
            try:
                from PySide6.QtGui import QFont

                QFont.Weight.Bold
                QFont.Weight(400)
            except BaseException as error:      # AttributeError: "QFont has no attribute 'Weight'"
                errors.append(error)

        thread = threading.Thread(target=work)
        thread.start()
        thread.join(10)
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
