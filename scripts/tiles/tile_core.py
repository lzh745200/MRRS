# -*- coding: utf-8 -*-
"""瓦片渲染纯函数核心（无 I/O、无 Pillow 强依赖，可独立单测）。

从 ``render_osm_tiles.py`` 抽出的纯计算逻辑：Web Mercator 投影、瓦片索引、
GCJ-02 → WGS-84 反算、比例尺量算、折线弧长/走向、文本自适应与碰撞避让。
渲染器与提取脚本都从这里引用，避免「改参数必须全量重渲 28 分钟才能验证」。
"""

from __future__ import annotations

import math
from typing import Any, List, Optional, Sequence, Tuple

TILE_SIZE = 256
# 路名走向取样窗口（像素）与最大旋转角
ROAD_LABEL_WINDOW = 22.0
ROAD_LABEL_MAX_ANGLE = 80.0
LABEL_MAX_WIDTH = TILE_SIZE - 12

_GCJ_A = 6378245.0
_GCJ_EE = 0.00669342162296594323


# ==================== 投影 ====================


def project(lon: float, lat: float, z: int) -> Tuple[float, float]:
    """经纬度 → 该缩放级下的世界像素坐标（EPSG:3857 Web Mercator）。"""
    world = float(TILE_SIZE) * (2 ** z)
    x = (lon + 180.0) / 360.0 * world
    clamped = max(min(lat, 85.05112878), -85.05112878)
    y = (1.0 - math.asinh(math.tan(math.radians(clamped))) / math.pi) / 2.0 * world
    return x, y


def unproject(px: float, py: float, z: int) -> Tuple[float, float]:
    """世界像素坐标 → 经纬度（投影逆变换）。"""
    world = float(TILE_SIZE) * (2 ** z)
    lon = px / world * 360.0 - 180.0
    n = math.pi - 2.0 * math.pi * py / world
    lat = math.degrees(math.atan(math.sinh(n)))
    return lon, lat


def tile_of(lon: float, lat: float, z: int) -> Tuple[int, int, float, float]:
    """经纬度 → (瓦片 x, 瓦片 y, 瓦片内像素 x, 瓦片内像素 y)。"""
    px, py = project(lon, lat, z)
    tx = int(px // TILE_SIZE)
    ty = int(py // TILE_SIZE)
    return tx, ty, px - tx * TILE_SIZE, py - ty * TILE_SIZE


# ==================== 坐标系转换 ====================


def gcj_transform_lat(x: float, y: float) -> float:
    """GCJ-02 纬度偏移量（原始多项式）。"""
    ret = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(y * math.pi) + 40.0 * math.sin(y / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (160.0 * math.sin(y / 12.0 * math.pi) + 320.0 * math.sin(y * math.pi / 30.0)) * 2.0 / 3.0
    return ret


def gcj_transform_lon(x: float, y: float) -> float:
    """GCJ-02 经度偏移量（原始多项式）。"""
    ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(x * math.pi) + 40.0 * math.sin(x / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (150.0 * math.sin(x / 12.0 * math.pi) + 300.0 * math.sin(x / 30.0 * math.pi)) * 2.0 / 3.0
    return ret


def gcj02_to_wgs84(lon: float, lat: float) -> Tuple[float, float]:
    """GCJ-02 → WGS-84（迭代收敛，误差 < 0.5 m）。"""
    wlon, wlat = lon, lat
    for _ in range(6):
        dlat = gcj_transform_lat(wlon - 105.0, wlat - 35.0)
        dlon = gcj_transform_lon(wlon - 105.0, wlat - 35.0)
        radlat = math.radians(wlat)
        magic = 1.0 - _GCJ_EE * math.sin(radlat) ** 2
        sqrtmagic = math.sqrt(magic)
        dlat = (dlat * 180.0) / ((_GCJ_A * (1.0 - _GCJ_EE)) / (magic * sqrtmagic) * math.pi)
        dlon = (dlon * 180.0) / (_GCJ_A / sqrtmagic * math.cos(radlat) * math.pi)
        wlon = lon - dlon
        wlat = lat - dlat
    return wlon, wlat


# ==================== 折线与注记几何 ====================


def seg_len(p: Tuple[float, float], q: Tuple[float, float]) -> float:
    """两点欧氏距离。"""
    return math.hypot(q[0] - p[0], q[1] - p[1])


def run_length(run: Sequence[Tuple[float, float]]) -> float:
    """折线总长度。"""
    total = 0.0
    for i in range(len(run) - 1):
        total += seg_len(run[i], run[i + 1])
    return total


def point_at_length(run: Sequence[Tuple[float, float]], target: float) -> Tuple[float, float]:
    """折线上弧长 target 处的点（target 夹到 [0, 总长]）。"""
    total = run_length(run)
    if total <= 0:
        return run[0]
    target = max(0.0, min(total, target))
    walked = 0.0
    for i in range(len(run) - 1):
        seg = seg_len(run[i], run[i + 1])
        if walked + seg >= target:
            ratio = (target - walked) / seg if seg > 0 else 0.0
            return (
                run[i][0] + (run[i + 1][0] - run[i][0]) * ratio,
                run[i][1] + (run[i + 1][1] - run[i][1]) * ratio,
            )
        walked += seg
    return run[-1]


def run_midpoint_angle(
    run: Sequence[Tuple[float, float]],
    window: float = ROAD_LABEL_WINDOW,
    max_angle: float = ROAD_LABEL_MAX_ANGLE,
) -> Tuple[Tuple[float, float], float]:
    """折线按长度取中点，并返回该处走向角（度，PIL rotate 约定）。

    - 走向取「中点前后各 window 像素」两点连线，避免短线段抖动；
    - 文字始终保持正向（|angle| ≤ 90）；接近垂直（> max_angle）退回水平；
    - 整条 run 短于 40px 或走向夹角 < 5° 时不旋转。
    """
    total = run_length(run)
    if total <= 0:
        return run[0], 0.0
    half = total / 2.0
    point = point_at_length(run, half)
    if total < 40.0:
        return point, 0.0
    win = min(window, total / 2.0)
    before = point_at_length(run, half - win)
    after = point_at_length(run, half + win)
    dx = after[0] - before[0]
    dy = after[1] - before[1]
    if abs(dx) < 1e-6 and abs(dy) < 1e-6:
        return point, 0.0
    angle = math.degrees(math.atan2(-dy, dx))
    if angle > 90.0:
        angle -= 180.0
    elif angle < -90.0:
        angle += 180.0
    if abs(angle) > max_angle or abs(angle) < 5.0:
        return point, 0.0
    return point, angle


def fit_text(draw, text: str, font, max_width: float) -> str:
    """注记文本按实际字宽自适应：放得下用全名，放不下截断并加省略号。"""
    if not text:
        return text
    left, _top, right, _bottom = draw.textbbox((0, 0), text, font=font)
    if right - left <= max_width:
        return text
    ellipsis = "\u2026"
    lo, hi = 1, len(text)
    best = ellipsis
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = text[:mid] + ellipsis
        left_c, _top_c, right_c, _bottom_c = draw.textbbox((0, 0), candidate, font=font)
        if right_c - left_c <= max_width:
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def boxes_overlap(a: Tuple[float, float, float, float], b: Tuple[float, float, float, float]) -> bool:
    """两个包围盒是否相交（半开边界：贴边不算重叠）。"""
    return not (a[2] < b[0] or a[0] > b[2] or a[3] < b[1] or a[1] > b[3])


def collides(box: Tuple[float, float, float, float], placed: Sequence[Tuple[float, float, float, float]]) -> bool:
    """候选注记框是否与已占位框（含固定占位）冲突。"""
    return any(boxes_overlap(box, other) for other in placed)


# ==================== 比例尺 / 署名占位 ====================


def nice_distance(target_m: float) -> float:
    """取 1/2/5×10^n 中离目标最近的「整数」距离（米）。"""
    candidates = [
        1, 2, 5, 10, 20, 50, 100, 200, 500,
        1000, 2000, 5000, 10000, 20000, 50000, 100000, 200000, 500000,
    ]
    best = candidates[-1]
    best_delta = None
    for value in candidates:
        delta = abs(value - target_m)
        if best_delta is None or delta < best_delta:
            best, best_delta = value, delta
    return float(best)


def format_distance(meters: float) -> str:
    """比例尺文字（<1km 用 m，否则 km）。"""
    if meters < 1000:
        return f"{int(meters)} m"
    return f"{int(meters / 1000)} km"


def scalebar_metrics(z: int, ty: int, tile_size: int = TILE_SIZE) -> Optional[dict]:
    """比例尺几何（与 `_draw_scalebar` 同口径）；返回 None 表示该瓦片不画比例尺。"""
    lat = unproject(0.0, ty * tile_size + tile_size / 2.0, z)[1]
    meters_per_pixel = 156543.03392 * max(0.05, math.cos(math.radians(lat))) / (2 ** z)
    target_m = meters_per_pixel * 62.0
    nice_m = nice_distance(target_m)
    bar_px = nice_m / meters_per_pixel
    if bar_px > tile_size - 24:
        return None
    x2 = tile_size - 6.0
    x1 = x2 - bar_px
    y = tile_size - 16.0
    return {
        "x1": x1,
        "x2": x2,
        "y": y,
        "label": format_distance(nice_m),
        "label_y": y - 9.0,
        "meters": nice_m,
    }


def scalebar_reserved_box(z: int, ty: int, tile_size: int = TILE_SIZE) -> Optional[Tuple[float, float, float, float]]:
    """比例尺占位框（含刻度与标签，略外扩 2px 容错）。"""
    metrics = scalebar_metrics(z, ty, tile_size)
    if metrics is None:
        return None
    return (
        metrics["x1"] - 4.0,
        metrics["label_y"] - 9.0,
        float(tile_size) - 2.0,
        float(tile_size) - 2.0,
    )


def attribution_reserved_box(
    draw, text: str, font, tile_size: int = TILE_SIZE
) -> Optional[Tuple[float, float, float, float]]:
    """署名占位框（与 `_draw_attribution` 同口径）；空文本返回 None。"""
    if not text:
        return None
    left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
    height = bottom - top
    width = right - left
    y = tile_size - height - 5
    return (2.0, float(y) - 2.0, 4.0 + width + 4.0, float(tile_size) - 1.0)


def collect_reserved_boxes(draw, z: int, ty: int, attribution: str, font) -> List[Tuple[float, float, float, float]]:
    """注记排布前应避让的固定占位（比例尺 + 署名）。"""
    boxes: List[Tuple[float, float, float, float]] = []
    scale_box = scalebar_reserved_box(z, ty)
    if scale_box is not None:
        boxes.append(scale_box)
    attr_box = attribution_reserved_box(draw, attribution, font)
    if attr_box is not None:
        boxes.append(attr_box)
    return boxes


def convert_coords(node: Any) -> Any:
    """递归把 GeoJSON 坐标里的 [lon, lat] 从 GCJ-02 转成 WGS-84。"""
    if isinstance(node, (list, tuple)):
        if len(node) >= 2 and all(isinstance(v, (int, float)) for v in node[:2]):
            lon, lat = gcj02_to_wgs84(float(node[0]), float(node[1]))
            return [lon, lat] + list(node[2:])
        return [convert_coords(item) for item in node]
    return node
