"""备份/恢复演练共用的数据清单计算与比对（只读，仅标准库）。

清单结构::

    {
      "format": 1,
      "db": {
        "tables": {"<table>": {"rows": 12, "sha256": "<hex>"}},
        "total_rows": 12
      },
      "uploads": {"count": 3, "bytes": 1024, "manifest_sha256": "<hex>"}
    }

- DB 逐表摘要：按主键（无主键用 rowid）排序后，逐行规范 JSON（sort_keys、
  紧凑分隔、非 JSON 类型转字符串/字节 hex）拼接换行后取 SHA-256；
- uploads 清单：按相对路径排序的 ``[{"path","size","sha256"}]`` 的规范 JSON 哈希；
- 写入端（BackupService）与校验端（restore_drill_service）共用本模块，口径单一。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

_CHUNK_SIZE = 1024 * 1024


def _json_default(value: Any) -> str:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    return str(value)


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(_CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _quote_ident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _pk_columns(conn: sqlite3.Connection, table: str) -> List[str]:
    rows = conn.execute(f"PRAGMA table_info({_quote_ident(table)})").fetchall()
    return [r[1] for r in sorted((r for r in rows if r[5] > 0), key=lambda r: r[5])]


def _table_digest(conn: sqlite3.Connection, table: str) -> str:
    pks = _pk_columns(conn, table)
    order = ", ".join(_quote_ident(c) for c in pks) if pks else "rowid"
    cur = conn.execute(f"SELECT * FROM {_quote_ident(table)} ORDER BY {order}")  # nosec B608
    columns = [d[0] for d in cur.description]
    digest = hashlib.sha256()
    for row in cur:
        item = dict(zip(columns, row))
        line = json.dumps(
            item, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=_json_default
        )
        digest.update(line.encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def compute_db_manifest(db_path: str) -> Dict[str, Any]:
    """计算 SQLite 库逐表行数 + 内容摘要。"""
    conn = sqlite3.connect(db_path)
    try:
        names = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
        ]
        tables: Dict[str, Dict[str, Any]] = {}
        total_rows = 0
        for name in names:
            rows = int(conn.execute(f"SELECT COUNT(*) FROM {_quote_ident(name)}").fetchone()[0])  # nosec B608
            tables[name] = {"rows": rows, "sha256": _table_digest(conn, name)}
            total_rows += rows
        return {"tables": tables, "total_rows": total_rows}
    finally:
        conn.close()


def compare_db_manifests(expected: Dict[str, Any], actual: Dict[str, Any]) -> List[str]:
    """比较期望/实际 DB 清单，返回差异列表（空表示一致）。"""
    exp_tables = expected.get("tables") or {}
    act_tables = actual.get("tables") or {}
    diffs: List[str] = []
    for name in sorted(set(exp_tables) | set(act_tables)):
        if name not in act_tables:
            diffs.append(f"table missing: {name}")
            continue
        if name not in exp_tables:
            diffs.append(f"unexpected table: {name}")
            continue
        exp = exp_tables[name]
        act = act_tables[name]
        if exp.get("rows") != act.get("rows"):
            diffs.append(f"table rows changed: {name} {exp.get('rows')} -> {act.get('rows')}")
        elif exp.get("sha256") != act.get("sha256"):
            diffs.append(f"table digest changed: {name}")
    return diffs


def build_upload_entry(rel_path: str, file_path: Path) -> Dict[str, Any]:
    """生成单个上传文件的清单项（路径统一 posix 分隔符）。"""
    return {
        "path": rel_path.replace("\\", "/"),
        "size": file_path.stat().st_size,
        "sha256": file_sha256(file_path),
    }


def finalize_uploads_manifest(entries: List[Dict[str, Any]]) -> Dict[str, Any]:
    """规范排序并计算 uploads 清单哈希。"""
    ordered = sorted(entries, key=lambda e: e["path"])
    manifest_sha = hashlib.sha256(
        json.dumps(ordered, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    return {
        "count": len(ordered),
        "bytes": sum(int(e["size"]) for e in ordered),
        "manifest_sha256": manifest_sha,
    }


def uploads_manifest_from_zip(zf: Any, prefix: str = "uploads/") -> Dict[str, Any]:
    """从备份 zip 计算 uploads 清单（不落盘）。"""
    entries: List[Dict[str, Any]] = []
    for info in sorted(zf.infolist(), key=lambda i: i.filename):
        if not info.filename.startswith(prefix) or info.is_dir():
            continue
        digest = hashlib.sha256()
        with zf.open(info) as fh:
            for chunk in iter(lambda: fh.read(_CHUNK_SIZE), b""):
                digest.update(chunk)
        entries.append({
            "path": info.filename[len(prefix):],
            "size": info.file_size,
            "sha256": digest.hexdigest(),
        })
    return finalize_uploads_manifest(entries)


def compare_uploads_manifests(expected: Dict[str, Any], actual: Dict[str, Any]) -> List[str]:
    """比较期望/实际 uploads 清单。"""
    diffs: List[str] = []
    for key in ("count", "bytes", "manifest_sha256"):
        if expected.get(key) != actual.get(key):
            diffs.append(f"uploads {key} changed: {expected.get(key)} -> {actual.get(key)}")
    return diffs


def read_backup_manifest(zf: Any) -> Optional[Dict[str, Any]]:
    """从备份 zip 的 backup_info.json 读取 data_manifest；缺失/非法返回 None。"""
    from app.utils.upload_helper import read_zip_member

    try:
        raw = read_zip_member(zf, "backup_info.json")
    except KeyError:
        return None
    try:
        info = json.loads(raw.decode("utf-8", errors="replace"))
    except (TypeError, ValueError):
        return None
    if not isinstance(info, dict):
        return None
    manifest = info.get("data_manifest")
    return manifest if isinstance(manifest, dict) else None
