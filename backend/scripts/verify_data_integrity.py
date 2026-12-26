#!/usr/bin/env python3
"""迁移/变更前后数据完整性快照与对账（只读，仅标准库）。

检查内容：
  - SQLite PRAGMA integrity_check / foreign_key_check
  - 逐表行数 + 按主键排序的规范 JSON 逐行 SHA-256 摘要
  - uploads 文件数 / 总字节 / 逐文件 SHA-256 / 清单 SHA-256
  - 审计 COUNT / MAX(id)
  - 可复现元数据：工具版本、脚本 SHA-256、git commit/分支/脏状态、
    执行时间、执行人、主机、平台、Python 版本、库文件 SHA-256/大小

用法：
  python backend/scripts/verify_data_integrity.py snapshot --db <db> --uploads <dir> \
      --out baseline.json [--operator <name>]
  python backend/scripts/verify_data_integrity.py compare --baseline baseline.json \
      --db <db> --uploads <dir> --out report.json [--strict-tool-match]

可选：
  --allow-rename old=new   允许旧表重命名为新表（可重复），默认不允许
  --allow-uploads-change   允许上传目录变化（默认要求清单哈希完全一致）
  --max-digest-rows N      单表摘要最多读取行数（默认 500000）
  --strict-tool-match      基线与当前脚本 SHA-256 不一致（或元数据缺失）时判失败；
                           签字验收必须开启

输出：`--out` 指向的 JSON 文件，以及同名 `.sha256` 校验文件。
退出码：0 = 通过；1 = 存在失败项；2 = 参数/运行错误。
"""
import argparse
import hashlib
import json
import os
import platform
import socket
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

TOOL_NAME = "verify_data_integrity.py"
TOOL_VERSION = "1.2.0"
_REPO_ROOT = Path(__file__).resolve().parents[2]


def _configure_stdio() -> None:
    """中文 Windows 控制台避免非 cp936 字符导致 UnicodeEncodeError。"""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def _script_sha256() -> str:
    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def _run_git(*args: str) -> str:
    try:
        out = subprocess.run(
            ["git", *args],
            cwd=str(_REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=5,
            encoding="utf-8",
            errors="replace",
        )
    except Exception:  # noqa: BLE001 - 无 git 环境时留空
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


def _git_meta() -> dict:
    commit = _run_git("rev-parse", "HEAD")
    branch = _run_git("rev-parse", "--abbrev-ref", "HEAD")
    status = _run_git("status", "--porcelain")
    if not commit:
        return {"commit": "", "branch": "", "dirty": None}
    return {"commit": commit, "branch": branch, "dirty": bool(status)}


def _file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _connect_ro(db: str) -> sqlite3.Connection:
    uri = Path(db).resolve().as_uri() + "?mode=ro"
    return sqlite3.connect(uri, uri=True)


def _table_names(conn: sqlite3.Connection) -> list:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    return [r[0] for r in rows]


def _pk_columns(conn: sqlite3.Connection, table: str) -> list:
    cols = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    return [c[1] for c in sorted((c for c in cols if c[5] > 0), key=lambda c: c[5])]


def _table_counts(conn: sqlite3.Connection) -> dict:
    counts = {}
    for name in _table_names(conn):
        # 表名来自 sqlite_master 自身枚举，非外部输入
        counts[name] = conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
    return counts


def _json_default(value):
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    return str(value)


def _table_digest(conn: sqlite3.Connection, table: str, max_rows: int):
    """按主键排序、逐行规范 JSON 的 SHA-256；无主键时用 rowid 排序。"""
    count = conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
    if count > max_rows:
        return None, f"table {table} rows={count} > max_digest_rows={max_rows}, digest skipped"
    pks = _pk_columns(conn, table)
    order = ", ".join(f'"{c}"' for c in pks) if pks else "rowid"
    cur = conn.execute(f'SELECT * FROM "{table}" ORDER BY {order}')
    col_names = [d[0] for d in cur.description]
    h = hashlib.sha256()
    for row in cur:
        item = dict(zip(col_names, row))
        line = json.dumps(item, sort_keys=True, ensure_ascii=False, default=_json_default, separators=(",", ":"))
        h.update(line.encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest(), None


def _uploads_manifest(root: str) -> dict:
    base = Path(root)
    files = []
    if base.exists():
        for p in sorted(base.rglob("*")):
            if p.is_file():
                h = hashlib.sha256(p.read_bytes()).hexdigest()
                files.append({
                    "path": p.relative_to(base).as_posix(),
                    "size": p.stat().st_size,
                    "sha256": h,
                })
    manifest_sha = hashlib.sha256(
        json.dumps(files, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    return {
        "count": len(files),
        "bytes": sum(f["size"] for f in files),
        "manifest_sha256": manifest_sha,
        "files": files,
    }


def _audit_tail(conn: sqlite3.Connection):
    if "audit_logs" not in _table_names(conn):
        return None
    row = conn.execute("SELECT COUNT(*), MAX(id) FROM audit_logs").fetchone()
    return {"count": row[0], "max_id": row[1]}


def take_snapshot(db: str, uploads: str, max_digest_rows: int, operator: str) -> dict:
    conn = _connect_ro(db)
    warnings = []
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        fk = conn.execute("PRAGMA foreign_key_check").fetchall()
        counts = _table_counts(conn)
        digests = {}
        for name in counts:
            digest, warn = _table_digest(conn, name, max_digest_rows)
            if warn:
                warnings.append(warn)
            if digest is not None:
                digests[name] = digest
        audit = _audit_tail(conn)
    finally:
        conn.close()
    db_path = Path(db).resolve()
    git = _git_meta()
    return {
        "meta": {
            "tool": TOOL_NAME,
            "tool_version": TOOL_VERSION,
            "script_sha256": _script_sha256(),
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "operator": operator,
            "host": socket.gethostname(),
            "platform": platform.platform(),
            "python": platform.python_version(),
            "git_commit": git["commit"],
            "git_branch": git["branch"],
            "git_dirty": git["dirty"],
            "db_sha256_scope": "physical_file_bytes (WAL 未 checkpoint 时可能不等于逻辑库内容；以逐表逻辑摘要为准)",
        },
        "db": str(db_path),
        "db_sha256": _file_sha256(str(db_path)),
        "db_size": db_path.stat().st_size,
        "integrity": integrity,
        "fk_violations": len(fk),
        "tables": counts,
        "digests": digests,
        "warnings": warnings,
        "audit": audit,
        "uploads_root": str(Path(uploads).resolve()),
        "uploads": _uploads_manifest(uploads),
    }


def _baseline_summary(snapshot: dict) -> dict:
    uploads = snapshot.get("uploads") or {}
    return {
        "db_sha256": snapshot.get("db_sha256"),
        "db_size": snapshot.get("db_size"),
        "integrity": snapshot.get("integrity"),
        "fk_violations": snapshot.get("fk_violations"),
        "table_count": len(snapshot.get("tables") or {}),
        "digest_count": len(snapshot.get("digests") or {}),
        "uploads": {
            "count": uploads.get("count"),
            "bytes": uploads.get("bytes"),
            "manifest_sha256": uploads.get("manifest_sha256"),
        },
        "audit": snapshot.get("audit"),
    }


def _check_tool_meta(baseline: dict, current: dict, strict_tool_match: bool):
    failures, warnings = [], []
    b_meta = baseline.get("meta") or {}
    c_meta = current.get("meta") or {}
    diffs, missing = [], []
    for key in ("tool_version", "script_sha256", "git_commit"):
        bv, cv = b_meta.get(key), c_meta.get(key)
        # 非 git 环境（打包安装）两边都为空时视为不可比，不判缺失
        if key == "git_commit" and not bv and not cv:
            continue
        if not bv or not cv:
            missing.append(key)
        elif bv != cv:
            diffs.append(f"{key}: baseline={str(bv)[:12]} current={str(cv)[:12]}")
    if diffs:
        msg = "tool script changed / metadata changed: " + "; ".join(diffs) + " (口径可能不可比)"
        if strict_tool_match:
            failures.append(msg)
        else:
            warnings.append(msg)
    if missing:
        msg = "tool metadata missing: " + ", ".join(missing)
        if strict_tool_match:
            failures.append(msg + " is required in strict mode")
        else:
            warnings.append(msg + " (old snapshot)")
    return failures, warnings


def _check_db_health(current: dict) -> list:
    failures = []
    if current["integrity"] != "ok":
        failures.append(f"integrity_check={current['integrity']}")
    if current["fk_violations"]:
        failures.append(f"foreign_key_check={current['fk_violations']}")
    return failures


def _check_tables(baseline: dict, current: dict, allow_renames: dict):
    failures, warnings = [], []
    base_tables = baseline.get("tables", {})
    cur_tables = current.get("tables", {})
    base_digests = baseline.get("digests", {})
    cur_digests = current.get("digests", {})
    for name, base_count in base_tables.items():
        target = allow_renames.get(name, name)
        if target not in cur_tables:
            suffix = f" (expected as {target})" if target != name else ""
            failures.append(f"table missing: {name}{suffix}")
            continue
        cur_count = cur_tables[target]
        if cur_count < base_count:
            failures.append(f"row loss: {name} {base_count} -> {cur_count}")
        elif cur_count > base_count:
            warnings.append(f"row increased: {name} {base_count} -> {cur_count}")
        else:
            bd = base_digests.get(name)
            cd = cur_digests.get(target)
            if bd and cd and bd != cd:
                failures.append(f"content digest changed with same row count: {name}")
    return failures, warnings


def _check_uploads(baseline: dict, current: dict, allow_uploads_change: bool) -> list:
    if allow_uploads_change:
        return []
    failures = []
    base_up = baseline.get("uploads", {})
    cur_up = current.get("uploads", {})
    for key in ("count", "bytes", "manifest_sha256"):
        if base_up.get(key) != cur_up.get(key):
            failures.append(f"uploads {key}: {base_up.get(key)} -> {cur_up.get(key)}")
    return failures


def _check_audit(baseline: dict, current: dict) -> list:
    base_audit, cur_audit = baseline.get("audit"), current.get("audit")
    if not base_audit or not cur_audit or cur_audit.get("max_id") is None:
        return []
    if base_audit.get("max_id") is not None and cur_audit["max_id"] < base_audit["max_id"]:
        return [f"audit max_id went backwards: {base_audit['max_id']} -> {cur_audit['max_id']}"]
    return []


def compare(baseline: dict, current: dict, allow_renames: dict, allow_uploads_change: bool,
            strict_tool_match: bool) -> dict:
    failures, warnings = [], []
    tool_failures, tool_warnings = _check_tool_meta(baseline, current, strict_tool_match)
    failures.extend(tool_failures)
    warnings.extend(tool_warnings)
    failures.extend(_check_db_health(current))
    table_failures, table_warnings = _check_tables(baseline, current, allow_renames)
    failures.extend(table_failures)
    warnings.extend(table_warnings)
    failures.extend(_check_uploads(baseline, current, allow_uploads_change))
    failures.extend(_check_audit(baseline, current))
    warnings.extend(current.get("warnings", []))
    return {"passed": not failures, "failures": failures, "warnings": warnings}


def _write_json_with_sha(path: str, payload: dict) -> str:
    raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    out_path = Path(path)
    out_path.write_bytes(raw)
    digest = hashlib.sha256(raw).hexdigest()
    Path(str(out_path) + ".sha256").write_text(
        f"{digest}  {out_path.name}\n", encoding="utf-8"
    )
    return digest


def main() -> int:
    _configure_stdio()
    parser = argparse.ArgumentParser(description="迁移/变更前后数据完整性快照与对账")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_snap = sub.add_parser("snapshot")
    p_snap.add_argument("--db", required=True)
    p_snap.add_argument("--uploads", required=True)
    p_snap.add_argument("--out", required=True)
    p_snap.add_argument("--max-digest-rows", type=int, default=500000)
    p_snap.add_argument("--operator", default=os.environ.get("USERNAME") or os.environ.get("USER") or "unknown")

    p_cmp = sub.add_parser("compare")
    p_cmp.add_argument("--baseline", required=True)
    p_cmp.add_argument("--db", required=True)
    p_cmp.add_argument("--uploads", required=True)
    p_cmp.add_argument("--out", required=True)
    p_cmp.add_argument("--allow-rename", action="append", default=[])
    p_cmp.add_argument("--allow-uploads-change", action="store_true")
    p_cmp.add_argument("--max-digest-rows", type=int, default=500000)
    p_cmp.add_argument("--strict-tool-match", action="store_true")
    p_cmp.add_argument("--operator", default=os.environ.get("USERNAME") or os.environ.get("USER") or "unknown")

    args = parser.parse_args()
    try:
        if args.cmd == "snapshot":
            snap = take_snapshot(args.db, args.uploads, args.max_digest_rows, args.operator)
            digest = _write_json_with_sha(args.out, snap)
            print(
                f"snapshot ok: {len(snap['tables'])} tables, digests={len(snap['digests'])}, "
                f"uploads={snap['uploads']['count']} files, warnings={len(snap['warnings'])}, "
                f"out_sha256={digest[:16]}…"
            )
            return 0

        baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8"))
        current = take_snapshot(args.db, args.uploads, args.max_digest_rows, args.operator)
        renames = {}
        for item in args.allow_rename:
            old, sep, new = item.partition("=")
            if sep:
                renames[old] = new
        result = compare(baseline, current, renames, args.allow_uploads_change, args.strict_tool_match)
        report = {
            "tool": TOOL_NAME,
            "tool_version": TOOL_VERSION,
            "generated_at": current["meta"]["generated_at"],
            "operator": current["meta"]["operator"],
            "baseline": args.baseline,
            "baseline_file_sha256": _file_sha256(args.baseline),
            "baseline_meta": baseline.get("meta"),
            "baseline_summary": _baseline_summary(baseline),
            "current_meta": current.get("meta"),
            "current": current,
            **result,
        }
        digest = _write_json_with_sha(args.out, report)
        print(json.dumps({
            "passed": result["passed"],
            "failures": result["failures"],
            "warnings": result["warnings"],
            "out_sha256": digest,
        }, ensure_ascii=False))
        return 0 if result["passed"] else 1
    except Exception as exc:  # noqa: BLE001 - CLI 顶层兜底
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
