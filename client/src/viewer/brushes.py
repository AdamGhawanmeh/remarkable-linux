"""The pencil and paintbrush textures reMarkable.exe 3.29 ships, and how it picks them.

The app's resources hold four sets of four 64 x 64 greyscale tiles (install.py copies
them to assets/brushes/): `pencil<n>-light.png`, `pencil<n>.png`, `pencil<n>-hard.png`
and `brush<n>.png` (qrc :/images/; a fifth set, `marker<n>.png`, is named but not
shipped). What 3.29 does with them (ARCHITECTURE.md 5.2):

- 0x140b2d940 loads the pencil sets as QImage::Format_Grayscale8 into four tables.
- Per point, a tile is picked by a hash of the point's position (0x140b0f540 and the
  others: `(uint)(x + y + 0.0f)` multiplied by 0xD6E8FEB86659FD93, folded, again, and
  folded: the low two bits) and, for pencils, by pressure: below 0.75 the light set,
  below 0.9 the plain one, else the hard one.
- The Paintbrush (0x140b2cdf0) draws each segment with a QPen whose brush is the
  QBitmap of `brush<hash>.png`, rotated by the point's direction (2 pi * byte / 255),
  when the point's speed is above 20; slower points draw solid.

The tiles are dithered black and white: black is graphite (the light tiles are mostly
paper, the hard ones mostly graphite). Here a pencil run keeps the renderer's
pressure opacity and is filled through its tile at 0.5 + 0.5 x coverage (coverage
1 - grey / 255): the app's grain, without a light stroke vanishing where its tile is
blank (how 3.29's legacy pencil rasteriser, 0x140b08d60, mixes tile and pressure was
not traced). The paintbrush bitmap is used as 3.29 uses it: set pixels take the
colour, the others nothing. These tiles are the legacy pencils' (tools 1, 7).

Version 2 pencils (13, 14) and the Shader (23) go through 3.29's strokev2 pipelines
(ARCHITECTURE.md 5.2, "strokev2 Shader and v2 pencil"), which shade per pixel; the second
half of this module ports them:

- the Shader: an 8-bit coverage buffer filled per pixel centre (no edge antialiasing)
  over the segment quads, round joins and round caps (both tessellator bytes are
  join 1 = round, cap 2 = round, selector 0x140b2ace0, context 0x140b0d080), each pixel
  taking min(1, op + 0.3 x pressure) x 255 with the per-point opacity op (from the
  speed) and the pressure interpolated along the segment, combined as a maximum
  (0x140b37640 -> 0x140b2f0a0); then the 32-bit blenders 0x140b053f0 / 0x140b059a0
  (additive for a white tint, else the luminance-weighted multiply composite) with the
  opaque stroke colour, on integers;
- the v2 pencils: FillPencil 0x140b13610, which sets the stroke colour on the pixels
  whose value noise (permutation table 0x140e8e1d0) is at most the pressure's density.
  The noise lattice is in device pixels anchored at the page origin (scale 1.0).

A stroke whose points never leave the first point draws nothing (0x140b326a0 / 0x140b32cc0
set the tessellator's state 2 only once a segment exists; the finish and the start cap act
only in state 2). The pixel loops are NumPy (imported lazily); the scalar helpers
(value_noise, pencil_noise, pencil_density, pencil_hit, dither, shade_pixel) are the
reference the vector code is tested against bit for bit.
"""

from __future__ import annotations

import math
import os
import struct
from functools import lru_cache
from pathlib import Path

ASSET_DIR = Path(__file__).resolve().parents[1] / "assets" / "brushes"
TEXTURE_SIZE = 64
_MIX = 0xD6E8FEB86659FD93          # -0x2917014799a6026d as an unsigned 64-bit factor
_M64 = (1 << 64) - 1
LIGHT_BELOW, PLAIN_BELOW = 0.75, 0.9    # pressure thresholds (0x14102b6f0, 0x140d2a18c)
BRUSH_MIN_SPEED = 20.0                  # 0x140e8ee70: textured only above this speed


def _f32(value: float) -> float:
    return struct.unpack("<f", struct.pack("<f", value))[0]


def texture_variant(x: float, y: float) -> int:
    """Which of a set's four tiles a point at (x, y) (scene coordinates) uses."""
    total = _f32(_f32(_f32(x) + _f32(y)) + 0.0)
    value = int(total) & 0xFFFFFFFF                     # cvttss2si, low 32 bits
    h = (value * _MIX) & _M64
    h = ((((h >> 32) ^ h) & _M64) * _MIX) & _M64
    return (((h >> 32) ^ h) & 0xFFFFFFFF) & 3


def pencil_texture(x: float, y: float, pressure: float) -> str:
    """The pencil tile for a point: its set by pressure, its variant by position."""
    suffix = "-light" if pressure < LIGHT_BELOW else "" if pressure < PLAIN_BELOW else "-hard"
    return f"pencil{texture_variant(x, y)}{suffix}.png"


def brush_texture(x: float, y: float, speed: float) -> str | None:
    """The paintbrush tile for a point, or None where 3.29 draws it solid."""
    return f"brush{texture_variant(x, y)}.png" if speed > BRUSH_MIN_SPEED else None


@lru_cache(maxsize=None)
def _source(name: str):
    """The tile as a Grayscale8 QImage, or None when the asset is missing."""
    from PySide6.QtGui import QImage

    for path in (str(ASSET_DIR / name), f":/images/{name}"):
        image = QImage(path)
        if not image.isNull():
            return image.convertToFormat(QImage.Format.Format_Grayscale8)
    return None


def available(name: str) -> bool:
    return _source(name) is not None


@lru_cache(maxsize=256)
def texture_tile(name: str, rgb: str, alpha: float):
    """The tile `name` painted in `rgb` (#rrggbb) at `alpha`: an ARGB image whose alpha
    is the ink's coverage. Brush tiles go through QBitmap as 3.29 makes them
    (QBitmap::fromImage: set pixels take the colour, the others nothing)."""
    from PySide6.QtGui import QBitmap, QColor, QImage

    source = _source(name)
    if source is None:
        return None
    color = QColor(rgb)
    out = QImage(source.size(), QImage.Format.Format_ARGB32)
    if name.startswith("brush"):
        mask = QBitmap.fromImage(QImage(source)).toImage().convertToFormat(QImage.Format.Format_Mono)
        for y in range(source.height()):
            for x in range(source.width()):
                on = mask.pixelIndex(x, y) == 1
                out.setPixelColor(x, y, QColor(color.red(), color.green(), color.blue(),
                                               round(255 * alpha) if on else 0))
    else:
        for y in range(source.height()):
            for x in range(source.width()):
                coverage = 1.0 - source.pixelColor(x, y).red() / 255.0
                out.setPixelColor(x, y, QColor(color.red(), color.green(), color.blue(),
                                               round(255 * alpha * (0.5 + 0.5 * coverage))))
    return out


@lru_cache(maxsize=None)
def tile_runs(name: str) -> tuple[tuple[tuple[int, int, int], ...], tuple[tuple[int, int, int], ...]] | None:
    """The tile's pixels as horizontal runs (x, y, length): (graphite / set, paper / not
    set). The tiles are pure black and white, so these draw them exactly as vectors."""
    source = _source(name)
    if source is None:
        return None
    on: list[tuple[int, int, int]] = []
    off: list[tuple[int, int, int]] = []
    for y in range(source.height()):
        x = 0
        while x < source.width():
            dark = source.pixelColor(x, y).red() < 128
            start = x
            while x < source.width() and (source.pixelColor(x, y).red() < 128) == dark:
                x += 1
            (on if dark else off).append((start, y, x - start))
    return tuple(on), tuple(off)


def tile_alphas(name: str, alpha: float) -> tuple[float, float]:
    """The alpha of a tile's set and unset pixels as texture_tile paints them."""
    if name.startswith("brush"):
        return alpha, 0.0
    return alpha, alpha * 0.5


# ------------------------------------------------------- strokev2 Shader and v2 pencils

# The noise permutation table, 256 bytes stored twice (0x140e8e1d0), so that perm[a + b]
# with a, b < 256 needs no wrap.
_PERM_HEX = ("177da13467754625f765cba97c7e2c7b"
             "98ee912dab72fd0ac088049df91e2348"
             "af3f4d5ab510606f85684ba25d3842f0"
             "083254e531d2adef8d01571202c68f39"
             "e1a03ad9a8cef5ccc706493c14e6d3e9"
             "5ec858094a9b210fdb82e2ca53ec2aac"
             "a5da37de2e6b629a6d43c4b27f9e0df3"
             "414fa6f819e073504433b880e8d0977a"
             "1ad4692bb3d5eb9492590ec31c4e704c"
             "fa2f18fb8c6cbabee4aab78b27bcf4f6"
             "84307790b48a86c152b6787956dcd103"
             "5bf19555cd9671d81f6429a4b1d699e7"
             "2647b9ae61c91d5f075c36febf7622dd"
             "830ba363ea51e3939cb0118e450c6e3e"
             "1bff00c23b74f2fc1315bb35cf814087"
             "3d28a7ed66df6a9fc5bdd78924201605")
PERM = tuple(bytes.fromhex(_PERM_HEX)) * 2          # 512 entries (table at 0x140e8e1d0)

NOISE_SCALE = 1.0       # [O] the noise lattice scale S: the context ctor 0x140b0d080 sets 1.0, never rewritten
SHADING_NORMAL_BLEND = "SHADING_NORMAL_BLEND"       # environment variable (any non-empty value)
SHADER_OPACITY_SPAN = (2.0, 10.0)                   # k = speed / 4 below / above which s = 0 / 1
PENCIL_DENSITY = (35.0, 165.0)                      # d = 35 + 165 x pressure / 255


def div255(x: int) -> int:
    """The composite's /255: (x + 0x101 >> 8) + x >> 8 (exact for 0 .. 65025)."""
    return (((x + 0x101) >> 8) + x) >> 8


def shader_opacity(k: float) -> float:
    """The Shader's per-point opacity factor (0x140b334d0) for k = speed / 4 (the parser's
    Point.speed already is the u16 point field x 0.25): s = 0 below 2, 1 above 10, else
    smoothstep((k - 2) / 8); factor = 0.8 + 0.2 (1 - s)."""
    lo, hi = SHADER_OPACITY_SPAN
    t = min(1.0, max(0.0, (k - lo) / (hi - lo)))
    return 0.8 + 0.2 * (1.0 - (3.0 - 2.0 * t) * t * t)


def normal_blend_set() -> bool:
    """SHADING_NORMAL_BLEND: any non-empty value turns the luminance weighting off."""
    return bool(os.environ.get(SHADING_NORMAL_BLEND))


def dither(c: int, x: int, y: int) -> int:
    """The coverage c dithered with the noise table (the 16-bit and flagged variants,
    0x140b051a0 / 0x140b055e0): c &= perm[perm[y & 255] + (x & 255)] | 0xF0. [I] The
    32-bit path the desktop takes is assumed not to (target flag +0x71 off): unused."""
    return c & (PERM[PERM[y & 255] + (x & 255)] | 0xF0)


def luminance_weighted(c: int, a: int, r: int, g: int, b: int) -> int:
    """c x (76 R + 150 G + 29 B) / A_D / 255 of the premultiplied destination: a dark
    destination takes less. A transparent destination (A_D = 0) leaves c as it is."""
    if a == 0:
        return c
    return c * min(255, (76 * r + 150 * g + 29 * b) // a) // 255


def shade_pixel(dst: int, color: tuple[int, int, int, int], c: int, normal_blend: bool | None = None) -> int:
    """One pixel of the 32-bit Shader blenders (0x140b053f0 / 0x140b059a0): `dst` is a
    premultiplied ARGB32 value, `color` the premultiplied (A, R, G, B) of the stroke at
    this point, `c` the 8-bit coverage. Returns the new premultiplied ARGB32 value."""
    if not c:
        return dst
    if normal_blend is None:
        normal_blend = normal_blend_set()
    da, dr, dg, db = dst >> 24, (dst >> 16) & 255, (dst >> 8) & 255, dst & 255
    ca, cr, cg, cb = color
    if cr == cg == cb == ca:                   # a white tint: additive
        return ((min(255, da + ca * c // 255) << 24) | (min(255, dr + cr * c // 255) << 16)
                | (min(255, dg + cg * c // 255) << 8) | min(255, db + cb * c // 255))
    if not normal_blend:
        c = luminance_weighted(c, da, dr, dg, db)
        if not c:
            return dst
    sa = div255(ca * c)
    inv = 255 - sa
    room = 255 - da

    def channel(d: int, s: int) -> int:
        return min(255, div255(d * inv + div255(s * c) * (room + d)))

    out_a = min(255, sa + da - div255(sa * da))
    return (out_a << 24) | (channel(dr, cr) << 16) | (channel(dg, cg) << 8) | channel(db, cb)


@lru_cache(maxsize=1)
def _perm_array():
    import numpy as np

    return np.array(PERM, dtype=np.int64)


def _div255_array(x):
    return (((x + 0x101) >> 8) + x) >> 8


def _shade_array(dst, color: tuple[int, int, int, int], c, normal_blend: bool):
    """shade_pixel over int64 arrays: `dst` the premultiplied ARGB32 values, `c` the
    coverage (all non-zero); the same integer arithmetic, so the same results."""
    import numpy as np

    da, dr, dg, db = dst >> 24, (dst >> 16) & 255, (dst >> 8) & 255, dst & 255
    ca, cr, cg, cb = color
    if cr == cg == cb == ca:                   # a white tint: additive
        return ((np.minimum(255, da + ca * c // 255) << 24) | (np.minimum(255, dr + cr * c // 255) << 16)
                | (np.minimum(255, dg + cg * c // 255) << 8) | np.minimum(255, db + cb * c // 255))
    if not normal_blend:
        lum = np.minimum(255, (76 * dr + 150 * dg + 29 * db) // np.where(da == 0, 1, da))
        c = np.where(da == 0, c, c * lum // 255)       # a zero coverage leaves dst as it is
    sa = _div255_array(ca * c)
    inv = 255 - sa
    room = 255 - da

    def channel(d, s):
        return np.minimum(255, _div255_array(d * inv + _div255_array(s * c) * (room + d)))

    out_a = np.minimum(255, sa + da - _div255_array(sa * da))
    return (out_a << 24) | (channel(dr, cr) << 16) | (channel(dg, cg) << 8) | channel(db, cb)


def shade_region(image, coverage: bytes, color: tuple[int, int, int, int],
                 origin: tuple[int, int] = (0, 0), dithered: bool = False,
                 normal_blend: bool | None = None) -> None:
    """Blend the stroke into `image` (QImage, ARGB32_Premultiplied) per pixel, with
    NumPy. `coverage` is w x h bytes (row-major) of the region the image holds; `color`
    the opaque premultiplied (A, R, G, B) of the stroke (3.29 does not scale it by the
    point opacity: that is in the coverage); `origin` is the region's pixel position in
    the target (the dither's x, y). Per pixel equal to shade_pixel."""
    import numpy as np

    w, h = image.width(), image.height()
    if w <= 0 or h <= 0:
        return
    if normal_blend is None:
        normal_blend = normal_blend_set()
    cov = np.frombuffer(coverage, dtype=np.uint8, count=w * h).reshape(h, w)
    ys, xs = np.nonzero(cov)
    if not len(ys):
        return
    c = cov[ys, xs].astype(np.int64)
    if dithered:
        perm = _perm_array()
        ox, oy = origin
        c = c & (perm[perm[(ys + oy) & 255] + ((xs + ox) & 255)] | 0xF0)
        keep = c > 0
        ys, xs, c = ys[keep], xs[keep], c[keep]
        if not len(c):
            return
    stride = image.bytesPerLine() // 4
    view = np.frombuffer(memoryview(image.bits()), dtype=np.uint32).reshape(h, stride)
    dst = view[ys, xs].astype(np.int64)
    view[ys, xs] = _shade_array(dst, color, c, normal_blend).astype(np.uint32)


def premultiplied(rgba: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    """(R, G, B, A8) -> the premultiplied (A, R, G, B)."""
    r, g, b, a = rgba
    return a, (r * a + 127) // 255, (g * a + 127) // 255, (b * a + 127) // 255


def _normal(p, q):
    dx, dy = q[0] - p[0], q[1] - p[1]
    length = math.hypot(dx, dy)
    return None if length == 0 else (-dy / length, dx / length)


def shader_rect(points, pad: int = 1) -> tuple[int, int, int, int] | None:
    """The integer (x, y, w, h) that holds every quad of (x, y, half_width, ...) points."""
    if not any(_normal(p, q) for p, q in zip(points, points[1:])):
        return None
    x0 = math.floor(min(p[0] - p[2] for p in points)) - pad
    y0 = math.floor(min(p[1] - p[2] for p in points)) - pad
    x1 = math.ceil(max(p[0] + p[2] for p in points)) + pad
    y1 = math.ceil(max(p[1] + p[2] for p in points)) + pad
    return x0, y0, x1 - x0, y1 - y0


def _distinct(points) -> list:
    """The points without a repeat of the previous point's position (the tessellator,
    0x140b326a0 / 0x140b32cc0, skips repeated identical points)."""
    out: list = []
    for p in points:
        if out and p[0] == out[-1][0] and p[1] == out[-1][1]:
            continue
        out.append(p)
    return out


def _window(rect, x0: float, y0: float, x1: float, y1: float):
    """The (i0, i1, j0, j1) pixel-index window of `rect` that holds the pixel centres in
    [x0, x1] x [y0, y1] (one pixel of margin), or None."""
    rx, ry, rw, rh = rect
    i0, i1 = max(0, math.floor(x0) - rx - 1), min(rw, math.ceil(x1) - rx + 1)
    j0, j1 = max(0, math.floor(y0) - ry - 1), min(rh, math.ceil(y1) - ry + 1)
    if i0 >= i1 or j0 >= j1:
        return None
    return i0, i1, j0, j1


def _centres(np, rect, window):
    """The pixel centres of the window: x as a (1, W) row, y as a (H, 1) column."""
    rx, ry = rect[0], rect[1]
    i0, i1, j0, j1 = window
    return (rx + np.arange(i0, i1) + 0.5)[None, :], (ry + np.arange(j0, j1) + 0.5)[:, None]


def shader_value(op: float, pressure: float) -> int:
    """The coverage byte 3.29's span fill writes (0x140b2f0a0): min(1, op + 0.3 p) x 255,
    rounded as floor(v x 255 + 0.5) [I: the rounding]."""
    return max(0, min(255, math.floor(min(1.0, op + 0.3 * pressure) * 255.0 + 0.5)))


def shader_coverage(points, rect: tuple[int, int, int, int]) -> bytes:
    """The Shader's 8-bit coverage over `rect` (pixels of the space `points` = (x, y,
    half_width, op, pressure) are in), w x h bytes, row-major (NumPy).

    A pixel is judged by its centre alone (3.29's span fill, 0x140b37640, has no edge
    antialiasing). It is inside a segment's quad (the segment +- the half-width along its
    normal, the half-width interpolated between the end points), or inside a round join /
    round cap, which are the discs of radius half-width around each point (join byte 1 and
    cap byte 2 for this pipeline; 0x140b30ba0 / 0x140b30590 fan around the joint with the
    previous half-width, 0x140b24610 a half-disc at the ends). [I] A turn below pi / 10
    gets a bevel pair in 3.29, here the disc covers it too, a tiny difference; and the
    op / pressure of a fan triangle is its joint's own values (per-vertex interpolation
    over fans not traced). op and pressure interpolate linearly along a segment by the
    clamped projection parameter t; a pixel takes min(1, op + 0.3 p) x 255
    (shader_value), the maximum over the shapes covering it (not a sum). Fewer than two
    distinct points: nothing."""
    import numpy as np

    rx, ry, rw, rh = rect
    cov = np.zeros((max(rh, 0), max(rw, 0)), dtype=np.uint8)
    pts = _distinct(points)
    if len(pts) < 2 or rw <= 0 or rh <= 0:
        return cov.tobytes()
    for p, q in zip(pts, pts[1:]):
        dx, dy = q[0] - p[0], q[1] - p[1]
        length = math.hypot(dx, dy)
        tx, ty = dx / length, dy / length
        nx, ny = -ty, tx
        pad = max(p[2], q[2])
        window = _window(rect, min(p[0], q[0]) - pad, min(p[1], q[1]) - pad,
                         max(p[0], q[0]) + pad, max(p[1], q[1]) + pad)
        if window is None:
            continue
        cx, cy = _centres(np, rect, window)
        ex, ey = cx - p[0], cy - p[1]
        s = ex * tx + ey * ty
        v = ex * nx + ey * ny
        t = np.minimum(1.0, np.maximum(0.0, s / length))
        half = p[2] + (q[2] - p[2]) * t
        inside = (s >= 0) & (s <= length) & (np.abs(v) <= half)
        op = p[3] + (q[3] - p[3]) * t
        pr = p[4] + (q[4] - p[4]) * t
        value = np.floor(np.minimum(1.0, op + 0.3 * pr) * 255.0 + 0.5)
        value = np.where(inside, np.minimum(255.0, np.maximum(0.0, value)), 0.0).astype(np.uint8)
        i0, i1, j0, j1 = window
        sub = cov[j0:j1, i0:i1]
        np.maximum(sub, value, out=sub)
    for p in pts:
        r = p[2]
        window = _window(rect, p[0] - r, p[1] - r, p[0] + r, p[1] + r)
        if window is None:
            continue
        cx, cy = _centres(np, rect, window)
        ex, ey = cx - p[0], cy - p[1]
        inside = (ex * ex + ey * ey) <= r * r
        value = np.where(inside, shader_value(p[3], p[4]), 0).astype(np.uint8)
        i0, i1, j0, j1 = window
        sub = cov[j0:j1, i0:i1]
        np.maximum(sub, value, out=sub)
    return cov.tobytes()


def shader_points(points) -> list[tuple[float, float, float, float, float]]:
    """(x, y, half_width, k = speed / 4, pressure 0..1) -> (x, y, half_width, op, pressure)
    with op the per-point opacity (0x140b334d0)."""
    return [(x, y, half, shader_opacity(k), pressure) for x, y, half, k, pressure in points]


def shader_image(points, color: tuple[int, int, int, int], normal_blend: bool | None = None):
    """The Shader stroke blended into a transparent image (QImage ARGB32_Premultiplied),
    as (image, x, y): the multiply composite over nothing is the colour at the coverage,
    so it carries the stroke into any painter or SVG that multiplies it. `points` are
    (x, y, half_width, op, pressure); `color` the opaque premultiplied (A, R, G, B).
    None for a stroke with no segment (a single point draws nothing)."""
    from PySide6.QtGui import QImage

    rect = shader_rect(points)
    if rect is None:
        return None
    coverage = shader_coverage(points, rect)
    image = QImage(rect[2], rect[3], QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(0)
    shade_region(image, coverage, color, normal_blend=normal_blend)
    return image, rect[0], rect[1]


def shade_into(image, points, color: tuple[int, int, int, int], dithered: bool = False,
               normal_blend: bool | None = None, origin: tuple[int, int] = (0, 0)):
    """Blend a Shader stroke into the pixels of `image` (ARGB32_Premultiplied, `points` in
    its pixels) over the stroke's bounds only; returns the (x, y, w, h) it touched, or
    None. `origin` is where the image sits in the real target (the dither's x, y)."""
    from PySide6.QtCore import QRect

    rect = shader_rect(points)
    if rect is None:
        return None
    bounds = QRect(*rect).intersected(image.rect())
    if bounds.isEmpty():
        return None
    rect = (bounds.x(), bounds.y(), bounds.width(), bounds.height())
    coverage = shader_coverage(points, rect)
    # shade_region takes the whole image, so a clipped rect shades the image's rows: work
    # on the sub-image when the stroke does not cover all of it.
    if rect[:2] == (0, 0) and rect[2:] == (image.width(), image.height()):
        shade_region(image, coverage, color, origin=origin, dithered=dithered, normal_blend=normal_blend)
        return rect
    part = image.copy(bounds)
    shade_region(part, coverage, color, origin=(origin[0] + rect[0], origin[1] + rect[1]),
                 dithered=dithered, normal_blend=normal_blend)
    from PySide6.QtGui import QPainter

    painter = QPainter(image)
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
    painter.drawImage(bounds.topLeft(), part)
    painter.end()
    return rect


# ----- v2 pencils (FillPencil, 0x140b13610)

def value_noise(a: float, b: float) -> int:
    """N(a, b): value noise, bilinear over perm[perm[b & 255] + (a & 255)] at the four
    lattice corners with 8-bit weights (255 - w) / w for the fractions."""
    ia, ib = math.floor(a), math.floor(b)
    wx, wy = int((a - ia) * 256), int((b - ib) * 256)

    def corner(i: int, j: int) -> int:
        return PERM[PERM[j & 255] + (i & 255)]

    v00 = corner(ia, ib)
    if wx == 0 and wy == 0:
        return v00
    top = (v00 * (255 - wx) + corner(ia + 1, ib) * wx) // 255
    bottom = (corner(ia, ib + 1) * (255 - wx) + corner(ia + 1, ib + 1) * wx) // 255
    return (top * (255 - wy) + bottom * wy) // 255


def pencil_noise(u: float, v: float, x: float, y: float) -> int:
    """n = N(u, v) >> 3 + ((N(7x, 7y) + 3 N(3x, 3y) + 2 N(x, y)) / 6 x 7 >> 3), with (u, v)
    the stroke attributes (arc length, signed distance) and (x, y) the pixel relative to
    the rasteriser's origin, both scaled by 1 / S (NOISE_SCALE)."""
    x, y = x / NOISE_SCALE, y / NOISE_SCALE
    u, v = u / NOISE_SCALE, v / NOISE_SCALE
    fine = (value_noise(7 * x, 7 * y) + 3 * value_noise(3 * x, 3 * y) + 2 * value_noise(x, y)) // 6
    return (value_noise(u, v) >> 3) + ((fine * 7) >> 3)


def pencil_density(d: float, h: float, v: float) -> int:
    """d': d for a stroke whose half-width h is at most 2; else d x 1 for |v| / h < 0.5,
    x (1 - smoothstep(2 (|v| / h - 0.5))) up to 1, and 0 beyond."""
    if h <= 2:
        return int(d)
    r = abs(v) / h
    if r < 0.5:
        return int(d)
    if r >= 1:
        return 0
    t = 2 * (r - 0.5)
    return int(d * (1.0 - (3.0 - 2.0 * t) * t * t))


def pencil_hit(u: float, v: float, x: float, y: float, d: float, h: float) -> bool:
    """FillPencil's per-pixel test: the pixel takes the stroke colour when n <= d'."""
    return pencil_noise(u, v, x, y) <= pencil_density(d, h, v)


def _value_noise_array(np, a, b):
    """value_noise over float arrays: the same integer arithmetic, element for element."""
    perm = _perm_array()
    ia, ib = np.floor(a).astype(np.int64), np.floor(b).astype(np.int64)
    wx, wy = ((a - ia) * 256).astype(np.int64), ((b - ib) * 256).astype(np.int64)

    def corner(i, j):
        return perm[perm[j & 255] + (i & 255)]

    top = (corner(ia, ib) * (255 - wx) + corner(ia + 1, ib) * wx) // 255
    bottom = (corner(ia, ib + 1) * (255 - wx) + corner(ia + 1, ib + 1) * wx) // 255
    return (top * (255 - wy) + bottom * wy) // 255        # wx = wy = 0 gives the corner itself


def _pencil_noise_array(np, u, v, x, y):
    x, y = x / NOISE_SCALE, y / NOISE_SCALE
    u, v = u / NOISE_SCALE, v / NOISE_SCALE
    fine = (_value_noise_array(np, 7 * x, 7 * y) + 3 * _value_noise_array(np, 3 * x, 3 * y)
            + 2 * _value_noise_array(np, x, y)) // 6
    return (_value_noise_array(np, u, v) >> 3) + ((fine * 7) >> 3)


def _pencil_density_array(np, d, h, v):
    safe = np.where(h > 2, h, 1.0)
    r = np.abs(v) / safe
    t = 2 * (r - 0.5)
    fall = d * (1.0 - (3.0 - 2.0 * t) * t * t)
    whole = d.astype(np.int64)
    return np.where(h <= 2, whole, np.where(r < 0.5, whole, np.where(r >= 1, 0, fall.astype(np.int64))))


def _pencil_hit_array(np, u, v, x, y, d, h):
    """pencil_hit over arrays (a boolean array)."""
    return _pencil_noise_array(np, u, v, x, y) <= _pencil_density_array(np, d, h, v)


def pencil_image(points, color: tuple[int, int, int, int], origin: tuple[float, float] | None = None,
                 clip: tuple[int, int, int, int] | None = None):
    """A v2 pencil stroke as (image, x, y): a transparent ARGB32_Premultiplied image of
    the stroke's bounds (optionally cut to `clip` = (x, y, w, h), in the space of
    `points`) in which the pixels FillPencil sets hold `color` ((R, G, B, A8), not
    anti-aliased). `points` are (x, y, half_width, pressure 0..1) in target pixels. The
    pixel loops are NumPy, equal to the scalar pencil_hit per pixel.

    A pixel centre inside a segment's quad (the segment +- the half-width, interpolated)
    or inside a point's disc of radius half-width (the union of 3.29's round join and
    round cap fans: both tessellator bytes are round for the v2 pencils, 0x140b2ace0)
    takes u = arc length, v = signed distance from the centre line, d = 35 + 165 x
    pressure and h = half-width, interpolated along the segment [I]. A pixel covered by a
    disc only uses its point's d and h, u = the arc length at the point and v = its
    distance to the point, signed by the side of the incoming segment (the first point's
    side of the first segment) [I]. A turn below pi / 10 is a bevel in 3.29; the disc
    covers it too [I: tiny difference]. The noise coordinate (x, y) is the pixel's integer
    position minus `origin`: [O] the lattice scale is 1.0 and the origin the page origin
    in device pixels (0x140b0d080), so it is (0, 0) for page-resolution points and
    matrix.map(0, 0) for points in device pixels. Fewer than two distinct points: None
    (a single point draws nothing)."""
    import numpy as np
    from PySide6.QtGui import QImage

    pts = _distinct(points)
    if len(pts) < 2:
        return None
    if origin is None:
        origin = (0, 0)
    rect = shader_rect(pts, pad=1)
    if rect is None:
        return None
    if clip is not None:
        cx0, cy0 = max(rect[0], clip[0]), max(rect[1], clip[1])
        cx1, cy1 = min(rect[0] + rect[2], clip[0] + clip[2]), min(rect[1] + rect[3], clip[1] + clip[3])
        if cx1 <= cx0 or cy1 <= cy0:
            return None
        rect = (cx0, cy0, cx1 - cx0, cy1 - cy0)
    x0, y0, w, h = rect
    ox, oy = origin
    pixel = (lambda r, g, b, a: (a << 24) | (r << 16) | (g << 8) | b)(*premultiplied(color)[1:], color[3])
    hits = np.zeros((h, w), dtype=bool)
    d0, d1 = PENCIL_DENSITY
    arcs = [0.0]
    normals = []
    for p, q in zip(pts, pts[1:]):
        dx, dy = q[0] - p[0], q[1] - p[1]
        length = math.hypot(dx, dy)
        tx, ty = dx / length, dy / length
        normals.append((-ty, tx))
        arcs.append(arcs[-1] + length)

    def mark(window, inside, u, v, dens, half):
        i0, i1, j0, j1 = window
        jj, ii = np.nonzero(inside)
        if not len(jj):
            return
        ok = _pencil_hit_array(np, u[jj, ii], v[jj, ii], (x0 + i0 + ii) - ox, (y0 + j0 + jj) - oy,
                               dens[jj, ii], half[jj, ii])
        hits[j0 + jj[ok], i0 + ii[ok]] = True

    for k, (p, q) in enumerate(zip(pts, pts[1:])):
        dx, dy = q[0] - p[0], q[1] - p[1]
        length = math.hypot(dx, dy)
        tx, ty = dx / length, dy / length
        nx, ny = normals[k]
        pad = max(p[2], q[2])
        window = _window(rect, min(p[0], q[0]) - pad, min(p[1], q[1]) - pad,
                         max(p[0], q[0]) + pad, max(p[1], q[1]) + pad)
        if window is None:
            continue
        cx, cy = _centres(np, rect, window)
        ex, ey = cx - p[0], cy - p[1]
        s = ex * tx + ey * ty
        v = ex * nx + ey * ny
        t = np.minimum(1.0, np.maximum(0.0, s / length))
        half = p[2] + (q[2] - p[2]) * t
        inside = (s >= 0) & (s <= length) & (np.abs(v) <= half)
        dens = d0 + d1 * (p[3] + (q[3] - p[3]) * t)
        mark(window, inside, arcs[k] + s, v, dens, half)
    for k, p in enumerate(pts):
        r = p[2]
        window = _window(rect, p[0] - r, p[1] - r, p[0] + r, p[1] + r)
        if window is None:
            continue
        cx, cy = _centres(np, rect, window)
        ex, ey = cx - p[0], cy - p[1]
        sq = ex * ex + ey * ey
        inside = sq <= r * r
        nx, ny = normals[k - 1 if k > 0 else 0]
        dist = np.sqrt(sq)
        v = np.where(ex * nx + ey * ny < 0, -dist, dist)
        shape = inside.shape
        mark(window, inside, np.full(shape, arcs[k]), v, np.full(shape, d0 + d1 * p[3]), np.full(shape, float(r)))
    buffer = np.where(hits, np.uint32(pixel), np.uint32(0)).astype("<u4")
    image = QImage(buffer.tobytes(), w, h, w * 4, QImage.Format.Format_ARGB32_Premultiplied).copy()
    return image, x0, y0
