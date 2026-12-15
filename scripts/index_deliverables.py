# -*- coding: utf-8 -*-
"""deliverables/ 按月归档索引生成器（3.7 工程化）。

扫描 `deliverables/` 顶层的日期化交付物（目录/文件名含 YYYYMMDD 或 YYYY-MM-DD），
按月份生成：
- `deliverables/ARCHIVE_INDEX.md`：总索引（月份倒序）；
- `deliverables/archive/<YYYY-MM>/INDEX.md`：该月索引（相对链接指向原位置，不移动文件，
  避免打断既有脚本/文档中的路径引用）。

用法::

    python scripts/index_deliverables.py
"""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DELIVERABLES = ROOT / "deliverables"

_DATE_RE = re.compile(r"(20\d{2})[-_]?(\d{2})[-_]?(\d{2})")


def _human_size(num: int) -> str:
    value = float(num)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{value:.1f} GB"


def _dir_size(path: Path) -> int:
    total = 0
    for item in path.rglob("*"):
        try:
            if item.is_file():
                total += item.stat().st_size
        except OSError:
            continue
    return total


def scan():
    """返回 {YYYY-MM: [(date, name, kind, size, path)]}（排除 archive 与索引自身）。"""
    groups = defaultdict(list)
    if not DELIVERABLES.is_dir():
        return groups
    for entry in sorted(DELIVERABLES.iterdir()):
        if entry.name in ("archive", "ARCHIVE_INDEX.md") or entry.name.startswith("."):
            continue
        match = _DATE_RE.search(entry.name)
        if not match:
            continue
        year, month, day = match.groups()
        key = f"{year}-{month}"
        kind = "目录" if entry.is_dir() else "文件"
        size = _dir_size(entry) if entry.is_dir() else entry.stat().st_size
        groups[key].append((f"{year}-{month}-{day}", entry.name, kind, size, entry))
    for key in groups:
        groups[key].sort(key=lambda item: (item[0], item[1]), reverse=True)
    return groups


def render():
    groups = scan()
    lines = ["# deliverables 归档索引（按月份）", "",
             "> 由 `scripts/index_deliverables.py` 生成；文件保留原位置，月份索引在 "
             "`deliverables/archive/<YYYY-MM>/INDEX.md`。", ""]
    archive_root = DELIVERABLES / "archive"
    for month in sorted(groups, reverse=True):
        items = groups[month]
        lines.append(f"## {month}（{len(items)} 项）")
        lines.append("")
        lines.append("| 日期 | 条目 | 类型 | 大小 |")
        lines.append("|---|---|---|---|")
        for date, name, kind, size, entry in items:
            suffix = "/" if entry.is_dir() else ""
            lines.append(f"| {date} | [{name}{suffix}]({name}{suffix}) | {kind} | {_human_size(size)} |")
        lines.append("")
        month_dir = archive_root / month
        month_dir.mkdir(parents=True, exist_ok=True)
        month_lines = [f"# {month} 交付物索引", ""]
        for date, name, kind, size, entry in items:
            suffix = "/" if entry.is_dir() else ""
            month_lines.append(
                f"- {date} [{name}{suffix}](../../{name}{suffix})（{kind}，{_human_size(size)}）"
            )
        month_lines.append("")
        (month_dir / "INDEX.md").write_text("\n".join(month_lines), encoding="utf-8")
    lines.append(f"生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    lines.append("")
    out = DELIVERABLES / "ARCHIVE_INDEX.md"
    out.write_text("\n".join(lines), encoding="utf-8")
    return out, groups


def main() -> int:
    out, groups = render()
    print(f"索引已生成：{out}（{len(groups)} 个月份）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
