#!/usr/bin/env python3
"""P0 样本库预演：真实 uploads + 加密备份 + 解密恢复 + 回滚 + RPO/RTO 实测。

隔离原则（不触碰生产数据）：
- 先记录源库/源 uploads/源密钥文件/生产本机备份身份文件的指纹（只读）；
- 源库以只读方式复制（db + -wal/-shm 侧车文件）再在沙箱内做 SQLite 一致性快照；
- 通过 ``BUMOFU_BACKEND_DIR_OVERRIDE`` + 显式 ``DATABASE_URL``/``UPLOAD_DIR``/
  ``BACKUP_DIR``/``RUNTIME_SECRETS_FILE``/``CONTROL_DATABASE_URL`` 等环境变量把
  所有派生路径钉在沙箱内，导入应用模块后逐项断言（不符即中止，不执行任何备份）；
- 使用真实 ``BackupService(db, backup_dir=...)`` 创建加密备份，真实
  ``restore_drill_service.run_restore_drill(backup_dir=...)`` 解密演练；
- 结束后复核源库/源 uploads/源密钥与生产备份身份文件指纹未变化；
- 沙箱内复制的明文密钥文件与解密展开目录在结束时清理，只留加密备份与证据 JSON。

用法：
  python scripts/p0_rehearsal.py --db backend/data/rural_revitalization.db \
      --uploads backend/uploads --secrets backend/data/runtime_secrets.json \
      --operator <name> [--out-dir .scratch/p0-rehearsal] [--report deliverables/P0样本库预演报告.md]
退出码：0 通过；1 未通过；2 参数/隔离/运行错误。
"""
from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(BACKEND))
sys.path.insert(0, str(BACKEND / "scripts"))


def _norm_path(value) -> str:
    return os.path.normcase(str(Path(str(value)).resolve()))


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _file_state(path: Path) -> dict:
    if not path.exists():
        return {"exists": False}
    st = path.stat()
    return {
        "exists": True,
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "sha256": _sha256(path),
    }


def _uploads_manifest(root: Path) -> dict:
    files = []
    if root.is_dir():
        for p in sorted(root.rglob("*")):
            if p.is_file():
                files.append(f"{p.relative_to(root).as_posix()}:{p.stat().st_size}")
    return {
        "count": len(files),
        "manifest_sha256": hashlib.sha256("\n".join(files).encode("utf-8")).hexdigest(),
    }


def _source_state(
    src_db: Path, src_uploads: Path, src_secrets: Path, origin_probe: Path
) -> dict:
    sidecars = {}
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(src_db) + suffix)
        sidecars[suffix] = _file_state(sidecar)
    return {
        "db": _file_state(src_db),
        "db_sidecars": sidecars,
        "uploads": _uploads_manifest(src_uploads),
        "secrets_file": _file_state(src_secrets),
        "prod_backup_origin": _file_state(origin_probe),
    }


def _copy_db_readonly(src: Path, dst: Path) -> None:
    """只读复制源库（含 -wal/-shm）到沙箱临时目录，再用 Backup API 生成单文件副本。"""
    staging = Path(tempfile.mkdtemp(prefix="p0_src_copy_"))
    try:
        staged = staging / src.name
        shutil.copy2(src, staged)
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(src) + suffix)
            if sidecar.exists():
                shutil.copy2(sidecar, Path(str(staged) + suffix))
        dst.parent.mkdir(parents=True, exist_ok=True)
        source = sqlite3.connect(str(staged))
        target = sqlite3.connect(str(dst))
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _setup_env(
    sandbox: Path, sandbox_db: Path, sandbox_uploads: Path, sandbox_backups: Path,
    sandbox_secrets: Path,
) -> None:
    env = {
        "BUMOFU_BACKEND_DIR_OVERRIDE": str(sandbox),
        "BUMOFU_DEV_MODE": "1",
        "ENVIRONMENT": "development",
        "DATABASE_URL": f"sqlite:///{sandbox_db.as_posix()}",
        "CONTROL_DATABASE_URL": f"sqlite:///{(sandbox / 'control' / 'control.db').as_posix()}",
        "UPLOAD_DIR": str(sandbox_uploads),
        "BACKUP_DIR": str(sandbox_backups),
        "RUNTIME_SECRETS_FILE": str(sandbox_secrets),
        "SPACES_DIR": str(sandbox / "spaces"),
        "EXPORT_DIR": str(sandbox / "exports"),
        "CACHE_DIR": str(sandbox / "cache"),
        "LOG_DIR": str(sandbox / "logs"),
        "LOG_FILE": str(sandbox / "logs" / "app.log"),
    }
    for key, value in env.items():
        os.environ[key] = value
    for sub in ("control", "spaces", "exports", "cache", "logs"):
        (sandbox / sub).mkdir(parents=True, exist_ok=True)


def _assert_isolation(
    sandbox: Path, sandbox_db: Path, sandbox_uploads: Path, sandbox_backups: Path,
    sandbox_secrets: Path,
) -> dict:
    """逐项断言应用实际解析路径都在沙箱内；任一不符抛出 RuntimeError。"""
    from app.core.config import settings
    from app.core.database import DATABASE_URL as engine_url, engine
    from app.services.backup_origin import _identity_path
    from app.services.backup_service import BackupService
    from app.utils.paths import (
        db_file_from_url, get_backup_path, get_data_path,
        get_runtime_uploads_path, get_space_paths,
    )
    from app.utils.runtime_secrets import _resolve_secrets_file

    expected_db = _norm_path(sandbox_db)
    expected_uploads = _norm_path(sandbox_uploads)
    expected_backups = _norm_path(sandbox_backups)
    expected_data = _norm_path(sandbox / "data")
    expected_secrets = _norm_path(sandbox_secrets)
    expected_origin = _norm_path(sandbox / "data" / "backup-origin.json")

    settings_db = db_file_from_url(settings.DATABASE_URL)
    engine_db = db_file_from_url(str(engine.url))
    engine_url_db = db_file_from_url(engine_url)
    control_db = db_file_from_url(settings.CONTROL_DATABASE_URL)
    space_paths = get_space_paths("default")
    settings_db_text = _norm_path(settings_db) if settings_db else str(settings.DATABASE_URL)
    engine_url_text = _norm_path(engine_url_db) if engine_url_db else engine_url
    engine_db_text = _norm_path(engine_db) if engine_db else str(engine.url)
    control_db_text = _norm_path(control_db) if control_db else settings.CONTROL_DATABASE_URL
    expected_control = _norm_path(sandbox / "control" / "control.db")
    expected_pii_key = _norm_path(sandbox / "keys" / "pii.key")

    checks = [
        ("settings.DATABASE_URL", settings_db_text, expected_db),
        ("core.database.DATABASE_URL", engine_url_text, expected_db),
        ("core.database.engine.url", engine_db_text, expected_db),
        ("settings.CONTROL_DATABASE_URL", control_db_text, expected_control),
        ("settings.UPLOAD_DIR", _norm_path(settings.UPLOAD_DIR), expected_uploads),
        ("paths.get_runtime_uploads_path", _norm_path(get_runtime_uploads_path()), expected_uploads),
        ("paths.get_backup_path", _norm_path(get_backup_path()), expected_backups),
        ("paths.get_data_path", _norm_path(get_data_path()), expected_data),
        ("paths.get_space_paths(default).backups", _norm_path(space_paths.backups), expected_backups),
        ("paths.get_space_paths(default).pii_key", _norm_path(space_paths.pii_key), expected_pii_key),
        ("runtime_secrets._resolve_secrets_file", _norm_path(_resolve_secrets_file()), expected_secrets),
        ("backup_origin._identity_path", _norm_path(_identity_path()), expected_origin),
        ("settings.SPACES_DIR", _norm_path(settings.SPACES_DIR), _norm_path(sandbox / "spaces")),
        ("settings.EXPORT_DIR", _norm_path(settings.EXPORT_DIR), _norm_path(sandbox / "exports")),
        ("settings.CACHE_DIR", _norm_path(settings.CACHE_DIR), _norm_path(sandbox / "cache")),
        ("settings.LOG_DIR", _norm_path(settings.LOG_DIR), _norm_path(sandbox / "logs")),
        ("settings.LOG_FILE", _norm_path(settings.LOG_FILE), _norm_path(sandbox / "logs" / "app.log")),
    ]
    failed = [name for name, actual, expected in checks if actual != expected]
    if failed:
        details = "; ".join(
            f"{name}: {actual} != {expected}" for name, actual, expected in checks if name in failed
        )
        raise RuntimeError(f"沙箱隔离断言失败（拒绝执行预演）: {details}")

    init_sig = inspect.signature(BackupService.__init__)
    init_params = [
        {"name": name, "default": None if p.default is inspect._empty else repr(p.default)}
        for name, p in init_sig.parameters.items()
    ]
    expected_params = [
        {"name": "self", "default": None},
        {"name": "db", "default": None},
        {"name": "backup_dir", "default": "None"},
    ]
    if init_params != expected_params:
        raise RuntimeError(f"BackupService 构造参数与预期不符: {init_params}")

    create_sig = inspect.signature(BackupService.create_backup)
    create_params = [
        {"name": name, "default": None if p.default is inspect._empty else repr(p.default)}
        for name, p in create_sig.parameters.items()
    ]
    return {
        "verified": True,
        "environment": settings.ENVIRONMENT,
        "checks": [
            {"name": name, "ok": True, "resolved": actual}
            for name, actual, _expected in checks
        ],
        "backup_service_init": init_params,
        "create_backup_params": create_params,
        "secret_source": {
            "name": "BACKUP_ENCRYPTION_KEY",
            "kind": "runtime_secrets.json",
            "resolved_path": str(Path(_resolve_secrets_file()).resolve()),
            "value_logged": False,
        },
    }


def _cleanup_sandbox(sandbox: Path, sandbox_secrets: Path) -> dict:
    """清理沙箱内明文密钥副本与解密展开目录（保留加密备份与证据 JSON）。"""
    cleaned_secrets = cleaned_extracted = False
    try:
        if sandbox_secrets.exists():
            sandbox_secrets.unlink()
            cleaned_secrets = True
    except OSError:
        pass
    try:
        extract_dir = sandbox / "extracted"
        if extract_dir.exists():
            shutil.rmtree(extract_dir, ignore_errors=True)
            cleaned_extracted = not extract_dir.exists()
    except OSError:
        pass
    return {"secrets_removed": cleaned_secrets, "extracted_removed": cleaned_extracted}


def _pick_row_table(snapshot: dict) -> str | None:
    for name, count in sorted(snapshot.get("tables", {}).items()):
        if count > 0 and name not in ("alembic_version", "sqlite_sequence"):
            return name
    return None


def _markdown(report: dict) -> str:
    iso = report["isolation"]
    src = report["source"]
    untouched = report["source_untouched"]
    lines = [
        "# P0 样本库预演报告（隔离沙箱：加密备份 + 解密恢复 + 回滚）",
        "",
        f"- 时间：{report['meta']['generated_at']}",
        f"- 执行人：{report['meta']['operator']}",
        f"- git commit：`{report['meta']['git_commit'][:12]}`（dirty={report['meta'].get('git_dirty')}）",
        f"- 源库：`{src['db']}`（sha256 `{src['db_sha256'][:16]}…`，{src['db_size']} 字节）",
        f"- 源 uploads：{src['uploads_count']} 个文件（{src['uploads_bytes']} 字节）",
        f"- 沙箱：`{report['sandbox']}`",
        "",
        "## 隔离核对（执行前断言，全部通过）",
        "",
        "- BackupService 构造参数：`(db, backup_dir=None)`；调用 `BackupService(session, backup_dir=<沙箱 backups>)`。",
        "- 密钥路径：`BACKUP_ENCRYPTION_KEY` 读取自 `RUNTIME_SECRETS_FILE`（沙箱内副本，值不落报告），"
        "本次口令非空；沙箱副本与解密展开目录在结束后清理。",
        "- 应用解析路径逐项断言在沙箱内（"
        + "；".join(sorted({c["name"] for c in iso["checks"]}))
        + "）。",
        "",
        "## 源数据未触碰核对",
        "",
        f"- 源库 sha256 前后一致：{untouched['source_db_unchanged']}（{untouched['db_sha256_before'][:16]}…）",
        f"- 源库 mtime 前后一致：{untouched['source_db_mtime_unchanged']}",
        f"- 源 uploads 清单前后一致：{untouched['uploads_unchanged']}",
        f"- 源密钥文件 sha256 前后一致：{untouched['secrets_unchanged']}",
        f"- 生产本机备份身份文件未变化：{untouched['prod_backup_origin_unchanged']}",
        f"- 沙箱内新建备份身份文件：{report['sandbox_origin_created']}",
        "",
        "## 结果",
        "",
        (
            f"- 备份：`{report['backup']['file']}`（{report['backup']['size']} 字节，"
            f"sha256 `{report['backup']['sha256'][:16]}…`，耗时 {report['backup']['seconds']:.2f}s）"
        ),
        f"- 加密备份形态：encrypted={report['backup']['encrypted']}；源库文件包含={report['backup']['db_included']}",
        (
            f"- 恢复演练：`{report['drill']['status']}`"
            f"（核对 {report['drill']['tables_checked']} 张表，耗时 {report['drill']['seconds']:.2f}s）"
        ),
        f"- 错误口令被拒：{report['wrong_password_rejected']}",
        (
            f"- 解密后逐表对账：{'通过' if report['decrypt_compare']['passed'] else '失败'}"
            f"（failures={report['decrypt_compare']['failures']}）"
        ),
        (
            f"- 模拟故障后对账：{'检测到差异' if not report['mutated_compare']['passed'] else '未检测到差异（异常）'}"
            f"（检测到行丢失={report['fault_detected']}，"
            f"failures={report['mutated_compare']['failures']}，"
            f"warnings={report['mutated_compare']['warnings']}）"
        ),
        (
            f"- 回滚后对账：{'通过' if report['rollback_compare']['passed'] else '失败'}"
            f"（failures={report['rollback_compare']['failures']}）"
        ),
        f"- RPO（最后一次备份到故障）：{report['rpo_seconds']:.2f}s",
        f"- RTO（故障到恢复可校验）：{report['rto_seconds']:.2f}s",
        (
            f"- 沙箱临时秘密文件清理：{report['sandbox_cleanup']['secrets_removed']}；"
            f"解密展开目录清理：{report['sandbox_cleanup']['extracted_removed']}"
        ),
        "",
        f"**结论：{'通过' if report['passed'] else '未通过'}**",
        "",
    ]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=str(BACKEND / "data" / "rural_revitalization.db"))
    parser.add_argument("--uploads", default=str(BACKEND / "uploads"))
    parser.add_argument("--secrets", default=str(BACKEND / "data" / "runtime_secrets.json"))
    parser.add_argument("--operator", default=os.environ.get("USERNAME") or "unknown")
    parser.add_argument("--out-dir", default=str(ROOT / ".scratch" / "p0-rehearsal"))
    parser.add_argument("--report", default="")
    args = parser.parse_args()

    src_db = Path(args.db).resolve()
    src_uploads = Path(args.uploads).resolve()
    src_secrets = Path(args.secrets).resolve()
    origin_probe = src_db.parent / "backup-origin.json"
    if not src_db.is_file() or not src_uploads.is_dir() or not src_secrets.is_file():
        print("源库/uploads/secrets 不存在", file=sys.stderr)
        return 2

    src_before = _source_state(src_db, src_uploads, src_secrets, origin_probe)

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    sandbox = Path(args.out_dir).resolve() / stamp
    sandbox_db = sandbox / "data" / "rural_revitalization.db"
    sandbox_uploads = sandbox / "uploads"
    sandbox_backups = sandbox / "backups"
    sandbox_secrets = sandbox / "runtime_secrets.json"
    sandbox.mkdir(parents=True, exist_ok=True)
    sandbox_backups.mkdir(parents=True, exist_ok=True)

    try:
        _copy_db_readonly(src_db, sandbox_db)
        shutil.copytree(src_uploads, sandbox_uploads)
        shutil.copy2(src_secrets, sandbox_secrets)
        _setup_env(sandbox, sandbox_db, sandbox_uploads, sandbox_backups, sandbox_secrets)

        import verify_data_integrity as vdi

        try:
            isolation = _assert_isolation(
                sandbox, sandbox_db, sandbox_uploads, sandbox_backups, sandbox_secrets
            )
        except Exception as exc:
            print(f"隔离断言失败: {exc}", file=sys.stderr)
            return 2

        import sqlalchemy as sa
        from sqlalchemy.orm import sessionmaker

        from app.services.backup_service import BackupService
        from app.services.restore_drill_service import run_restore_drill
        from app.utils.runtime_secrets import get_secret

        password = get_secret("BACKUP_ENCRYPTION_KEY")
        if not password:
            print("缺少 BACKUP_ENCRYPTION_KEY，无法创建加密备份", file=sys.stderr)
            return 2

        baseline = vdi.take_snapshot(str(sandbox_db), str(sandbox_uploads), 500000, args.operator)
        baseline_path = sandbox / "baseline.json"
        baseline_path.write_text(json.dumps(baseline, ensure_ascii=False, indent=2), encoding="utf-8")

        engine = sa.create_engine(f"sqlite:///{sandbox_db.as_posix()}")
        session = sessionmaker(bind=engine)()
        try:
            svc = BackupService(session, backup_dir=str(sandbox_backups))
            if _norm_path(svc.database_path) != _norm_path(sandbox_db):
                raise RuntimeError(f"BackupService.database_path 越界: {svc.database_path}")
            if _norm_path(svc.uploads_dir) != _norm_path(sandbox_uploads):
                raise RuntimeError(f"BackupService.uploads_dir 越界: {svc.uploads_dir}")
            if _norm_path(svc.backup_dir) != _norm_path(sandbox_backups):
                raise RuntimeError(f"BackupService.backup_dir 越界: {svc.backup_dir}")
            t0 = time.monotonic()
            record = svc.create_backup(
                description="P0 sample rehearsal (encrypted, isolated)", include_uploads=True,
                password=password,
            )
            backup_seconds = time.monotonic() - t0
        finally:
            session.close()
            engine.dispose()

        backup_path = Path(record.file_path)
        if _norm_path(backup_path.parent) != _norm_path(sandbox_backups):
            print(f"备份文件写到了沙箱外: {backup_path}", file=sys.stderr)
            return 2
        backup_encrypted = BackupService._is_encrypted(str(backup_path))
        if backup_encrypted:
            plain_for_check = BackupService._decrypt_to_temp(str(backup_path), password)
        else:
            plain_for_check = str(backup_path)
        try:
            with zipfile.ZipFile(plain_for_check) as _zf:
                backup_names = _zf.namelist()
        finally:
            if backup_encrypted:
                try:
                    os.remove(plain_for_check)
                except OSError:
                    pass
        backup_db_included = "data/rural_revitalization.db" in backup_names
        backup_uploads_included = sum(1 for n in backup_names if n.startswith("uploads/"))

        t1 = time.monotonic()
        drill = run_restore_drill(backup_dir=str(sandbox_backups))
        drill_seconds = time.monotonic() - t1

        # 演练会把结果写入 SystemConfig（沙箱库）——以演练后的工作副本作为故障前基线
        pre_fault = vdi.take_snapshot(str(sandbox_db), str(sandbox_uploads), 500000, args.operator)

        wrong_password_rejected = False
        try:
            tmp_wrong = BackupService._decrypt_to_temp(str(backup_path), password + "_wrong")
        except ValueError:
            wrong_password_rejected = True
        else:
            try:
                os.remove(tmp_wrong)
            except OSError:
                pass

        plain = BackupService._decrypt_to_temp(str(backup_path), password)
        extract_dir = sandbox / "extracted"
        try:
            with zipfile.ZipFile(plain) as zf:
                zf.extractall(extract_dir)
        finally:
            try:
                os.remove(plain)
            except OSError:
                pass
        decrypted_db = extract_dir / "data" / "rural_revitalization.db"
        decrypted_uploads = extract_dir / "uploads"
        decrypted = vdi.take_snapshot(str(decrypted_db), str(decrypted_uploads), 500000, args.operator)
        decrypt_compare = vdi.compare(baseline, decrypted, {}, False, True)

        # 模拟故障：删除一行有数据的表记录
        row_table = _pick_row_table(pre_fault)
        fault_detected = False
        mutated_compare = {"passed": True, "failures": [], "warnings": ["no row table to mutate"]}
        if row_table:
            conn = sqlite3.connect(str(sandbox_db))
            try:
                quoted = '"' + row_table.replace('"', '""') + '"'
                conn.execute(f"DELETE FROM {quoted} WHERE rowid = (SELECT MIN(rowid) FROM {quoted})")
                conn.commit()
            finally:
                conn.close()
            fault_ts = time.monotonic()
            mutated = vdi.take_snapshot(str(sandbox_db), str(sandbox_uploads), 500000, args.operator)
            mutated_compare = vdi.compare(pre_fault, mutated, {}, False, True)
            fault_detected = (not mutated_compare["passed"]) and any(
                f.startswith("row loss") for f in mutated_compare["failures"]
            )

        # 回滚：释放应用连接池并退出 WAL，再用解密后的备份库覆盖沙箱库
        if not row_table:
            fault_ts = time.monotonic()
        try:
            from app.core.database import engine as app_engine

            app_engine.dispose()
        except Exception:  # noqa: BLE001 - 释放失败不阻断回滚
            pass
        conn = sqlite3.connect(str(sandbox_db), timeout=30)
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.commit()
        finally:
            conn.close()
        shutil.copyfile(decrypted_db, sandbox_db)
        if decrypted_uploads.is_dir():
            shutil.copytree(decrypted_uploads, sandbox_uploads, dirs_exist_ok=True)
        restored = vdi.take_snapshot(str(sandbox_db), str(sandbox_uploads), 500000, args.operator)
        rollback_compare = vdi.compare(baseline, restored, {}, False, True)
        rto_seconds = time.monotonic() - fault_ts

        created_at = record.created_at
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        rpo_seconds = max(0.0, (datetime.now(timezone.utc) - created_at).total_seconds())

        src_after = _source_state(src_db, src_uploads, src_secrets, origin_probe)
        untouched = {
            "source_db_unchanged": src_after["db"] == src_before["db"],
            "db_sha256_before": src_before["db"].get("sha256", ""),
            "source_db_mtime_unchanged": (
                src_after["db"].get("mtime_ns") == src_before["db"].get("mtime_ns")
            ),
            "uploads_unchanged": src_after["uploads"] == src_before["uploads"],
            "secrets_unchanged": (
                src_after["secrets_file"].get("sha256") == src_before["secrets_file"].get("sha256")
            ),
            "prod_backup_origin_unchanged": (
                src_after["prod_backup_origin"] == src_before["prod_backup_origin"]
            ),
        }
        sandbox_origin_created = (sandbox / "data" / "backup-origin.json").is_file()

        cleanup = _cleanup_sandbox(sandbox, sandbox_secrets)

        passed = (
            drill.get("status") == "ok_encrypted"
            and backup_encrypted
            and backup_db_included
            and backup_uploads_included == src_before["uploads"]["count"]
            and wrong_password_rejected
            and decrypt_compare["passed"]
            and fault_detected
            and rollback_compare["passed"]
            and all(untouched[k] for k in (
                "source_db_unchanged", "source_db_mtime_unchanged", "uploads_unchanged",
                "secrets_unchanged", "prod_backup_origin_unchanged",
            ))
            and sandbox_origin_created
        )
        report = {
            "meta": {
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "operator": args.operator,
                "git_commit": (vdi._git_meta() or {}).get("commit", ""),
                "git_dirty": (vdi._git_meta() or {}).get("dirty"),
                "tool_version": vdi.TOOL_VERSION,
            },
            "source": {
                "db": str(src_db),
                "db_sha256": src_before["db"].get("sha256", ""),
                "db_size": src_before["db"].get("size", 0),
                "uploads_count": src_before["uploads"]["count"],
                "uploads_bytes": baseline.get("uploads", {}).get("bytes", 0),
            },
            "sandbox": str(sandbox),
            "isolation": isolation,
            "source_untouched": untouched,
            "sandbox_origin_created": sandbox_origin_created,
            "backup": {
                "file": backup_path.name,
                "size": backup_path.stat().st_size,
                "sha256": _sha256(backup_path),
                "seconds": backup_seconds,
                "encrypted": backup_encrypted,
                "db_included": backup_db_included,
                "uploads_included": backup_uploads_included,
            },
            "drill": {
                "status": drill.get("status"),
                "tables_checked": drill.get("tables_checked"),
                "error_type": drill.get("error_type"),
                "seconds": drill_seconds,
            },
            "wrong_password_rejected": wrong_password_rejected,
            "decrypt_compare": decrypt_compare,
            "mutated_compare": mutated_compare,
            "fault_detected": fault_detected,
            "mutated_table": row_table,
            "rollback_compare": rollback_compare,
            "rpo_seconds": rpo_seconds,
            "rto_seconds": rto_seconds,
            "sandbox_cleanup": cleanup,
            "passed": passed,
        }

        report_path = Path(args.report) if args.report else (
            ROOT / "deliverables" / f"P0样本库预演报告-{stamp}.md"
        )
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(_markdown(report), encoding="utf-8")
        (sandbox / "rehearsal.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(json.dumps({
            "passed": passed, "report": str(report_path), "sandbox": str(sandbox),
            "rpo": rpo_seconds, "rto": rto_seconds,
        }, ensure_ascii=False))
        return 0 if passed else 1
    finally:
        _cleanup_sandbox(sandbox, sandbox_secrets)


if __name__ == "__main__":
    raise SystemExit(main())
