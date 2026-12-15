# -*- coding: utf-8 -*-
"""瓦片渲染纯函数核心（tile_core）单测 + 注记避让比例尺/署名回归。"""

import math
import sys
from pathlib import Path

import pytest

TILES = Path(__file__).resolve().parents[3] / "scripts" / "tiles"
if str(TILES) not in sys.path:
    sys.path.insert(0, str(TILES))

import tile_core as tc  # noqa: E402


class TestProjection:
    def test_project_unproject_roundtrip(self):
        x, y = tc.project(106.7, 26.6, 14)
        lon, lat = tc.unproject(x, y, 14)
        assert lon == pytest.approx(106.7, abs=1e-6)
        assert lat == pytest.approx(26.6, abs=1e-6)

    def test_tile_of(self):
        tx, ty, px, py = tc.tile_of(106.7, 26.6, 14)
        assert isinstance(tx, int) and isinstance(ty, int)
        assert 0 <= px < 256 and 0 <= py < 256

    def test_lat_clamped(self):
        x1, y1 = tc.project(0.0, 90.0, 5)
        x2, y2 = tc.project(0.0, 85.05112878, 5)
        assert (x1, y1) == (x2, y2)


class TestGcj:
    def test_roundtrip_returns_wgs84(self):
        lon, lat = tc.gcj02_to_wgs84(106.6, 26.5)
        assert (lon, lat) != (106.6, 26.5)
        assert abs(lon - 106.6) < 0.01 and abs(lat - 26.5) < 0.01

    def test_convert_coords_nested(self):
        node = [[106.6, 26.5], [106.7, 26.6, 12], "not-a-point"]
        out = tc.convert_coords(node)
        assert out[0][0] != 106.6 and len(out[1]) == 3
        assert tc.convert_coords("x") == "x"


class TestGeometry:
    def test_length_and_point(self):
        run = [(0.0, 0.0), (10.0, 0.0), (10.0, 10.0)]
        assert tc.seg_len(run[0], run[1]) == 10.0
        assert tc.run_length(run) == 20.0
        assert tc.point_at_length(run, 15.0) == (10.0, 5.0)
        assert tc.point_at_length(run, -5.0) == (0.0, 0.0)
        assert tc.point_at_length(run, 99.0) == (10.0, 10.0)
        assert tc.point_at_length([(1.0, 1.0)], 5.0) == (1.0, 1.0)

    def test_point_at_length_zero_segment(self):
        run = [(0.0, 0.0), (0.0, 0.0), (0.0, 10.0)]
        assert tc.point_at_length(run, 0.0) == (0.0, 0.0)

    def test_midpoint_angle_empty_and_short(self):
        assert tc.run_midpoint_angle([(1.0, 2.0)]) == ((1.0, 2.0), 0.0)
        mid, ang = tc.run_midpoint_angle([(0.0, 0.0), (10.0, 0.0)])
        assert mid == (5.0, 0.0) and ang == 0.0

    def test_midpoint_angle_directions(self):
        _, ang = tc.run_midpoint_angle([(0.0, 0.0), (100.0, 0.0)])
        assert ang == 0.0  # 水平（|angle| < 5° 不旋转）
        _, ang = tc.run_midpoint_angle([(0.0, 0.0), (100.0, 100.0)])
        assert ang == pytest.approx(-45.0)
        _, ang = tc.run_midpoint_angle([(0.0, 0.0), (100.0, -100.0)])
        assert ang == pytest.approx(45.0)
        _, ang = tc.run_midpoint_angle([(0.0, 0.0), (0.0, 100.0)])
        assert ang == 0.0  # 垂直退回水平
        # 角度 >90 时翻转 180：反向 45° 线（保持正向可读，取 -45°）
        _, ang = tc.run_midpoint_angle([(100.0, 100.0), (0.0, 0.0)])
        assert ang == pytest.approx(-45.0)

    def test_midpoint_zero_vector(self):
        run = [(0.0, 0.0), (50.0, 0.0), (0.0, 0.0)]
        _, ang = tc.run_midpoint_angle(run, window=1.0)
        assert ang == 0.0


class _FakeDraw:
    def textbbox(self, xy, text, font=None, **kw):
        width = len(text) * 6
        return (xy[0], xy[1] - 5, xy[0] + width, xy[1] + 5)


class TestTextAndCollision:
    def test_fit_text(self):
        draw = _FakeDraw()
        assert tc.fit_text(draw, "", None, 100) == ""
        assert tc.fit_text(draw, "短", None, 100) == "短"
        out = tc.fit_text(draw, "很长的道路名称测试文本", None, 30)
        assert out.endswith("\u2026") and len(out) < len("很长的道路名称测试文本")
        assert tc.fit_text(draw, "abc", None, 1) == "\u2026"

    def test_boxes_and_collides(self):
        a = (0, 0, 10, 10)
        # 贴边也算冲突（标签紧贴时需避让）
        assert tc.boxes_overlap(a, (10, 10, 20, 20)) is True
        assert tc.boxes_overlap(a, (11, 11, 20, 20)) is False
        assert tc.boxes_overlap(a, (5, 5, 15, 15)) is True
        assert tc.collides(a, [(20, 20, 30, 30)]) is False
        assert tc.collides(a, [(5, 5, 15, 15)]) is True

    def test_distance_format(self):
        assert tc.nice_distance(62) == 50.0
        assert tc.nice_distance(9999999) == 500000.0
        assert tc.format_distance(500) == "500 m"
        assert tc.format_distance(2000) == "2 km"


class TestReservedOverlays:
    def test_scalebar_metrics_and_box(self):
        m = tc.scalebar_metrics(14, 6938)
        assert m is not None and m["x2"] > m["x1"] and m["label"]
        box = tc.scalebar_reserved_box(14, 6938)
        assert box is not None and box[2] > box[0] and box[3] > box[1]
        # 比例尺过长时不绘制（用极小的瓦片尺寸触发保护分支）
        assert tc.scalebar_metrics(14, 6938, tile_size=60) is None
        assert tc.scalebar_reserved_box(14, 6938, tile_size=60) is None

    def test_attribution_and_collect(self):
        draw = _FakeDraw()
        assert tc.attribution_reserved_box(draw, "", None) is None
        box = tc.attribution_reserved_box(draw, "© OSM", None)
        assert box is not None and box[2] > box[0]
        boxes = tc.collect_reserved_boxes(draw, 14, 6938, "© OSM", None)
        assert len(boxes) == 2
        assert len(tc.collect_reserved_boxes(draw, 14, 6938, "", None)) == 1


class TestRendererAvoidance:
    def test_label_in_reserved_area_is_skipped(self):
        from PIL import Image, ImageDraw, ImageFont

        import render_osm_tiles as R

        renderer = R.Renderer({"lines": [], "polys": [], "places": []}, None, "OSM")
        # CI Linux 可能没有中文字体：显式注入 Pillow 内置字体 + ASCII 文本，断言跨平台
        font = ImageFont.load_default()
        renderer.fonts.available = True
        renderer.fonts._cache[9] = font
        renderer.fonts._cache[10] = font
        img = Image.new("RGB", (R.TILE_SIZE, R.TILE_SIZE), R.COLOR_BACKGROUND)
        draw = ImageDraw.Draw(img)
        reserved = R.collect_reserved_boxes(draw, 14, 6938, "OSM", font)
        assert reserved, "应有比例尺/署名占位"
        sx = (reserved[0][0] + reserved[0][2]) / 2.0
        sy = (reserved[0][1] + reserved[0][3]) / 2.0
        inside = R.LabelCandidate(0, 1, "IN", sx, sy, 10, R.LABEL_COLOR_PLACE)
        outside = R.LabelCandidate(0, 1, "OUT", 20.0, 20.0, 10, R.LABEL_COLOR_PLACE)
        renderer._label_candidates = lambda *a, **k: [inside, outside]
        renderer._draw_labels(img, draw, lambda lon, lat: (0, 0), 14, 6938,
                              (0, 0, 256, 256), (0, 0, 256, 256), [])
        assert len(renderer.last_text_boxes) == 1
        box = renderer.last_text_boxes[0]
        for r in reserved:
            assert not R.collides(box, [r])
