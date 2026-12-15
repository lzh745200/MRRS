# -*- coding: utf-8 -*-
"""抽样验证：注记不落入比例尺/署名占位区域（3.6 验收）。

用真实图层重新渲染抽样瓦片（不落盘），检查 `Renderer.last_text_boxes` 与
`collect_reserved_boxes()` 是否相交；同时统计每张瓦片的注记数量。

用法::

    python scripts/tiles/verify_label_avoidance.py --tiles .scratch/osm/tiles-v7 --sample 200
"""
from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import render_osm_tiles as R  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="抽样验证注记避让比例尺/署名")
    ap.add_argument("--tiles", required=True, help="已渲染瓦片目录（用于确定抽样范围）")
    ap.add_argument("--input", default=".scratch/osm/layers-fine.pkl")
    ap.add_argument("--geojson", default=str(R.GEOJSON))
    ap.add_argument("--sample", type=int, default=200)
    ap.add_argument("--min-zoom", type=int, default=10)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--out", default="")
    args = ap.parse_args(argv)

    root = Path(args.tiles)
    tiles = []
    for z in range(args.min_zoom, 15):
        zd = root / str(z)
        if not zd.is_dir():
            continue
        for png in zd.rglob("*.png"):
            parts = png.relative_to(root).with_suffix("").parts
            if len(parts) == 3:
                tiles.append((int(parts[0]), int(parts[1]), int(parts[2])))
    if not tiles:
        print("[错误] 没有可抽样的瓦片", file=sys.stderr)
        return 2
    rng = random.Random(args.seed)
    picked = sorted(rng.sample(tiles, min(args.sample, len(tiles))))

    layers = R.load_layers(Path(args.input))
    admin = R.load_admin_geo(Path(args.geojson))
    renderer = R.Renderer(layers, admin, R.DEFAULT_ATTRIBUTION, 2)
    from PIL import Image, ImageDraw

    bad = []
    total_labels = 0
    checked = 0
    for z, tx, ty in picked:
        renderer.render_tile(z, tx, ty)
        boxes = list(getattr(renderer, "last_text_boxes", []))
        _ = ImageDraw.Draw(Image.new("RGB", (256, 256)))
        # 重新计算占位（与 _draw_labels 同口径）
        # 注意：这里需与渲染时同一字体表，直接用 renderer 的 9px 字体
        reserved = R.collect_reserved_boxes(_, z, ty, renderer.attribution, renderer.fonts.get(9))
        checked += 1
        total_labels += len(boxes)
        for box in boxes:
            if R.collides(box, reserved):
                bad.append({"tile": [z, tx, ty], "box": list(box)})
                break
    result = {
        "tiles_checked": checked,
        "total_labels": total_labels,
        "overlap_tiles": len(bad),
        "bad_examples": bad[:5],
        "sample": args.sample,
    }
    if args.out:
        Path(args.out).write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n",
                                  encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))
    return 0 if not bad else 1


if __name__ == "__main__":
    raise SystemExit(main())
