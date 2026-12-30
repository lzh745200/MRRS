"""数据同步服务"""

import json
import logging
import re
import uuid
import zipfile
from dataclasses import dataclass
from datetime import timezone, datetime
from typing import Dict, List, Any, Optional, cast
from pathlib import Path
from contextlib import contextmanager
from sqlalchemy import insert, text, update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.error_handler import app_logger, BusinessLogicError
from app.core.transaction import safe_commit
from app.models.base import is_datetime_type
from app.models.data_sync import DataSyncLog, DataConflict
from app.services.encrypted_package import create_encrypted_package, extract_encrypted_package
import hashlib as _hashlib
from fastapi import HTTPException

from app.core.async_utils import run_in_thread
from app.utils.upload_helper import ensure_zip_within_limit, read_zip_member

logger = logging.getLogger(__name__)
# 预编译正则表达式，避免每次调用重新编译
_TABLE_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# 数据包「解压后」体积上限（压缩炸弹防线）。
# multipart 中间件对 /api/v1/data-sync 放行 512MB **压缩包**（见
# middleware/body_size_limit.py 的分级表），而 data.json 是 JSON 文本、压缩比很高，
# 一个几 MB 的 zip 解压后可达成 GB 级 —— 直接在事件循环里 json.loads 全量物化会撑爆进程。
# 合法导入远小于此值（对应配置项 package_max_size_mb 默认 100MB），故 1GB 兜底足够宽松，
# 只会拦下病态样本。control_package / permission-packages 用的是 200MB 的共享常量，
# 数据包语义更重，这里单独给阈值。
_MAX_DATA_PACKAGE_UNCOMPRESSED_BYTES = 1024 * 1024 * 1024

# 允许同步的表名白名单（防止 SQL 注入）
_ALLOWED_TABLES = frozenset({
    "users",
    "organizations",
    "projects",
    "funds",
    "work_logs",
    "supported_villages",
    "schools",
    "policies",
    "attachments",
    "audit_logs",
    "data_packages",
    "sync_logs",
    "data_conflicts",
    "machine_codes",
    "update_logs",
    "fund_budgets",
})

# 敏感表: 禁止导入(防提权/数据篡改)
_SENSITIVE_TABLES = frozenset({"users", "machine_codes", "audit_logs"})

# ══════════════════════════════════════════════════════════════
# 年度板块同步表：单一常量源（W2-T1）
# 键 = 模型 __tablename__（单数真实表名），值 = 中文标签。
# 历史缺陷：此处曾用复数幽灵名（village_populations 等），
# 与 supported_village.py 的真实单数 __tablename__ 不一致，
# 导致 10 张年度数据表静默丢失增量同步。
# ══════════════════════════════════════════════════════════════
_SYNC_TABLE_LABELS = {
    "supported_villages": "帮扶村",
    "village_population": "人口数据",
    "village_income": "收入数据",
    "organizations": "组织",
    "policies": "政策",
    "force_investment": "专项投入",
    "industry_support": "产业帮扶",
    "infrastructure_improvement": "基础设施",
    "party_building_support": "党建帮扶",
    "medical_support": "医疗帮扶",
    "consumption_support": "消费帮扶",
    "employment_support": "就业帮扶",
    "education_support": "教育帮扶",
}

# 注入白名单纳入年度表（与核心业务表并集）
_ALLOWED_TABLES = _ALLOWED_TABLES | frozenset(_SYNC_TABLE_LABELS)


def _sha256_of_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    """分块计算文件 SHA-256。

    原先用 ``path.read_bytes()`` 整包读入再哈希：512MB 的数据包会额外占用
    512MB 峰值内存（外加一份 bytes 拷贝）。分块读取把峰值压到 1MB。
    """
    digest = _hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass
class ExportConfig:
    """导出配置参数对象"""

    since: Optional[datetime] = None
    modules: Optional[List[str]] = None
    include_files: bool = False
    user_id: Optional[int] = None
    user_name: Optional[str] = None


# 上报台账单次导出上限：台账是整库同步包的一部分，十万级上报全量物化会撑爆内存与包体。
# 需要完整台账时应分批同步（导出端会显式告警截断条数）。
_REPORT_LEDGER_EXPORT_LIMIT = 50_000


class DataSyncService:
    """数据同步服务"""

    def __init__(self):
        from app.utils.paths import get_app_data_dir

        self.logger = app_logger
        self.sync_dir = get_app_data_dir() / "data_sync"
        try:
            self.sync_dir.mkdir(exist_ok=True)
        except Exception as e:
            self.logger.warning(f"创建同步目录失败: {e}")

        # 支持同步的表（W2-T1 单一常量源）：仅保留真实存在于模型元数据的表，
        # 防止幽灵表名静默丢数据
        from app.models import Base as _Base

        self.syncable_tables = {
            name: label
            for name, label in _SYNC_TABLE_LABELS.items()
            if name in _Base.metadata.tables
        }
        _missing_meta = set(_SYNC_TABLE_LABELS) - set(self.syncable_tables)
        if _missing_meta:
            self.logger.warning(
                f"同步表配置了但模型元数据缺失（将被忽略）: {sorted(_missing_meta)}"
            )

    def current_sync_dir(self) -> Path:
        """返回当前数据空间的同步包目录。

        默认空间保留实例属性 ``sync_dir``（旧测试会直接替换该属性）；恢复
        空间必须走自己的 exports/data_sync，不能写回默认空间。
        """
        from app.core.space_context import get_current_space_id

        if get_current_space_id() == "default":
            return self.sync_dir
        from app.utils.paths import get_runtime_exports_path

        directory = get_runtime_exports_path("data_sync")
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    @contextmanager
    def _get_db_context(self):
        """数据库连接上下文管理器，确保连接正确关闭"""
        db_gen = get_db()
        db = next(db_gen)
        try:
            yield db
        finally:
            try:
                db.close()
            except Exception as e:
                self.logger.error(f"关闭数据库连接失败: {e}")

    def export_incremental(
        self,
        config: ExportConfig,
    ) -> Dict[str, Any]:
        """
        导出增量数据包

        Args:
            config: 导出配置参数对象

        Returns:
            导出结果字典
        """
        try:
            export_time = datetime.now(timezone.utc)
            # 秒级时间戳不足以区分同秒并发（双击导出 / 两管理员同时点）：此前包名无
            # 随机后缀，两个请求写同一 zip 路径，后者 "w" 截断前者，两条 DataSyncLog
            # 指向同一文件、先完成者被覆盖。追加短 uuid 消除碰撞（与
            # backup_service.create_backup 的既有做法一致）。
            package_name = (
                f"export_{export_time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
            )

            self.logger.info(f"开始导出增量数据: {package_name}")

            # 使用上下文管理器确保连接正确关闭
            with self._get_db_context() as db:
                sync_log = DataSyncLog(
                    sync_type="export",
                    status="processing",
                    package_name=package_name,
                    since_time=config.since,
                    modules=config.modules or list(self.syncable_tables.keys()),
                    include_files=config.include_files,
                    user_id=config.user_id,
                    user_name=config.user_name,
                    started_at=export_time,
                )
                db.add(sync_log)
                safe_commit(db, self.logger)
                db.refresh(sync_log)

                # 准备导出数据
                export_data: Dict[str, Any] = {
                    "export_info": {
                        "package_name": package_name,
                        "exported_at": export_time.isoformat(),
                        "since": config.since.isoformat() if config.since else None,
                        "modules": config.modules or list(self.syncable_tables.keys()),
                        "include_files": config.include_files,
                        "version": "1.0.0",
                    },
                    "data": {},
                }

                # 导出表数据（W2-T1：单表异常显式上报，不再静默丢表）
                total_records = 0
                export_errors: Dict[str, str] = {}
                tables_to_export = [
                    t for t in (config.modules or list(self.syncable_tables.keys()))
                    if t in self.syncable_tables
                ]

                for table_name in tables_to_export:
                    try:
                        # 同步实现：整个 export_incremental 已由端点放入工作线程，
                        # Session 不能跨线程复用（SQLAlchemy Session 非线程安全）。
                        records = self._export_table_data(db, table_name, config.since)
                        export_data["data"][table_name] = records
                        total_records += len(records)
                        self.logger.info(f"表 {table_name} 导出 {len(records)} 条记录")
                    except Exception as e:
                        logger.warning('export_incremental 兜底失败（已降级）: %s', e, exc_info=True)
                        export_errors[table_name] = str(e)
                        export_data["data"][table_name] = []

                # 上报台账随包走（W27，W26-P0-6）
                # ------------------------------------------------------------
                # data_reports 有 6 个外键（source/target_org_id → organizations、
                # submitted_by/reviewed_by/created_by → users、package_id → data_packages），
                # **不能**直接塞进 data 表清单（目标机没有对应 ID 时会 FK 违约）。
                # 故按「组织编码 + 用户名」做**规范化**导出（v1.16.4 的组织编码
                # = 行政区划代码，是跨机匹配唯一依据），导入端再解析回本机 ID。
                try:
                    export_data["report_ledger"] = self._export_report_ledger(db)
                    ledger_meta = getattr(self, "_last_report_ledger_meta", None)
                    if ledger_meta and ledger_meta.get("truncated"):
                        # 截断不再只写日志：上报台账是审计材料，缺失必须进入
                        # 导出结果与同步日志，否则调用方会把"少导了台账"当成功。
                        export_errors["report_ledger"] = (
                            f"上报台账共 {ledger_meta['total']} 条，超过单次导出上限 "
                            f"{ledger_meta['limit']} 条，仅导出前 {ledger_meta['exported']} 条；"
                            "请分批同步"
                        )
                except Exception as e:  # pragma: no cover - 防御分支
                    logger.warning('export_incremental 兜底失败（已降级）: %s', e, exc_info=True)
                    export_errors["report_ledger"] = str(e)
                    export_data["report_ledger"] = []

                # 保存数据包
                package_path = self._save_export_package(export_data, package_name, config.include_files)

                # 更新同步日志
                sync_log.status = "completed"
                sync_log.package_path = str(package_path)
                sync_log.total_records = total_records
                sync_log.success_records = total_records
                sync_log.completed_at = datetime.now(timezone.utc)
                sync_log.details = {"tables": {k: len(v) for k, v in export_data["data"].items()}}
                safe_commit(db, self.logger)

                result = {
                    "success": not export_errors,
                    "package_name": package_name,
                    "package_path": str(package_path),
                    "total_records": total_records,
                    "exported_at": export_time.isoformat(),
                    "size": package_path.stat().st_size if package_path.exists() else 0,
                    "message": (
                        f"数据导出完成，{len(export_errors)} 张表失败"
                        if export_errors else "数据导出成功"
                    ),
                }
                if export_errors:
                    result["errors"] = export_errors
                    # 同步日志标记失败，便于 UI/审计追溯
                    sync_log.status = "failed"
                    sync_log.details = {
                        **(sync_log.details or {}),
                        "errors": export_errors,
                    }
                    # 2026-09-30 深审修复：此处必须立即提交。本方法返回后
                    # _get_db_context 只做 db.close()，未提交的改动被隐式回滚
                    # → 部分失败的导出在 sync_logs 永久记为 completed（静默失效，
                    # UI/审计看不到失败）。
                    safe_commit(db, self.logger)

                self.logger.info("data_exported: %s", result)
                return result

        except Exception as e:
            self.logger.error(f"导出数据失败: {str(e)}")
            raise BusinessLogicError(f"数据导出失败: {str(e)}")

    def _export_table_data(
        self, db: Session, table_name: str, since: Optional[datetime] = None
    ) -> List[Dict[str, Any]]:
        """导出表数据（同步实现；端点负责整体放入工作线程）。

        SQLAlchemy ``Session`` 非线程安全，因此这里**不**再自行切线程：调用方
        必须让 Session 的创建与全部查询留在同一线程。
        """
        try:
            # 构建查询（表名已在调用处通过 syncable_tables 白名单验证）
            safe_table = self._validate_table_name(table_name)
            if since:
                query = text(f"""
                    SELECT * FROM {safe_table}
                    WHERE updated_at > :since OR created_at > :since
                    ORDER BY id
                """)  # nosec B608 — _validate_table_name 白名单验证
                result = db.execute(query, {"since": since})
            else:
                query = text(f"SELECT * FROM {safe_table} ORDER BY id")  # nosec B608 - safe_table 已白名单校验
                result = db.execute(query)

            rows = result.fetchall()
            columns = result.keys()

            # 转换为可序列化格式
            records = []
            for row in rows:
                row_dict = dict(zip(columns, row))
                # 处理特殊类型
                for key, value in row_dict.items():
                    if hasattr(value, "isoformat"):
                        row_dict[key] = value.isoformat()
                    elif isinstance(value, bytes):
                        row_dict[key] = value.hex()
                records.append(row_dict)

            return records

        except Exception as e:
            # W2-T1：不再吞成空列表——向上传播，由调用方计入 errors 明细
            self.logger.error(f"导出表 {table_name} 数据失败: {str(e)}")
            raise

    def _save_export_package(self, export_data: Dict[str, Any], package_name: str, include_files: bool) -> Path:
        """保存导出数据包（同步实现；端点负责整体放入工作线程）。"""
        package_path = self.current_sync_dir() / f"{package_name}.zip"

        with zipfile.ZipFile(package_path, "w", zipfile.ZIP_DEFLATED) as zipf:
            # 分块编码并直接写入 ZIP 成员。旧的 json.dumps(export_data) 会先构造
            # 一份完整 JSON 字符串，再由 writestr 编码成字节，峰值内存同时包含
            # 记录对象、完整字符串和字节内容；iterencode 保持相同 JSON 结构，
            # 但不再额外生成整包字符串。ZIP 内 data.json 的契约不变。
            encoder = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"))
            with zipf.open("data.json", "w") as member:
                for chunk in encoder.iterencode(export_data):
                    member.write(chunk.encode("utf-8"))

            # 如果需要，打包上传文件
            if include_files:
                from app.utils.paths import get_runtime_uploads_path

                uploads_dir = get_runtime_uploads_path()
                resolved_uploads = uploads_dir.resolve()
                if uploads_dir.exists():
                    for item in uploads_dir.rglob("*"):
                        if item.is_file():
                            # 路径安全校验：确保文件仍在 uploads_dir 内部
                            try:
                                item.resolve().relative_to(resolved_uploads)
                            except ValueError:
                                self.logger.warning(f"跳过不安全的上传文件路径: {item}")
                                continue
                            arcname = f"files/{item.relative_to(uploads_dir)}"
                            zipf.write(item, arcname)

        self.logger.info(f"数据包已保存: {package_path}")
        return package_path

    async def import_package(
        self,
        package_path: str,
        strategy: str = "skip",  # skip/overwrite/merge/manual
        user_id: Optional[int] = None,
        user_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """导入数据包"""
        try:
            self.logger.info(f"开始导入数据包: {package_path}")

            package_file = Path(package_path)
            if not package_file.exists():
                raise BusinessLogicError("数据包文件不存在")

            # 加载数据包
            import_data = await self._load_import_package(package_file)
            if not import_data:
                raise BusinessLogicError("数据包格式错误")

            export_info = import_data.get("export_info", {})
            package_name = export_info.get("package_name", "unknown")

            # 使用上下文管理器确保连接正确关闭
            with self._get_db_context() as db:
                sync_log = DataSyncLog(
                    sync_type="import",
                    status="processing",
                    package_name=package_name,
                    package_path=package_path,
                    conflict_strategy=strategy,
                    user_id=user_id,
                    user_name=user_name,
                    started_at=datetime.now(timezone.utc),
                )
                db.add(sync_log)
                safe_commit(db, self.logger)
                db.refresh(sync_log)

                # 导入数据
                result = {
                    "success": False,
                    "package_name": package_name,
                    "imported_at": datetime.now(timezone.utc).isoformat(),
                    "total_records": 0,
                    "success_records": 0,
                    "failed_records": 0,
                    "inserted_count": 0,
                    "updated_count": 0,
                    "skipped_count": 0,
                    "conflicts": [],
                    "errors": [],
                }

                data_dict = import_data.get("data", {})
                for table_name, records in data_dict.items():
                    if table_name not in self.syncable_tables:
                        continue
                    # 敏感表硬禁止导入（防止构造 ZIP 覆盖用户/机器码/审计数据提权）
                    if table_name in _SENSITIVE_TABLES:
                        result["errors"].append(f"禁止导入敏感表: {table_name}")
                        continue

                    try:
                        import_result = await self._import_table_data(
                            db, table_name, records, strategy, cast(int, sync_log.id)
                        )
                        result["total_records"] += import_result["total"]
                        result["success_records"] += import_result["success"]
                        result["failed_records"] += import_result["failed"]
                        result["inserted_count"] += import_result.get("inserted", 0)
                        result["updated_count"] += import_result.get("updated", 0)
                        result["skipped_count"] += import_result.get("skipped", 0)
                        result["conflicts"].extend(import_result["conflicts"])

                    except Exception as e:
                        error_msg = f"导入表 {table_name} 失败: {str(e)}"
                        result["errors"].append(error_msg)
                        self.logger.error(error_msg)

                # 上报台账重映射导入（W27，W26-P0-6）
                # 抽成 `_apply_report_ledger` 便于单测覆盖"台账失败不阻断整包导入"
                # 这一分支（原内联 try/except 只能靠完整 import_package 流程触发）。
                self._apply_report_ledger(db, import_data, result)

                # 更新同步日志（有逐表错误时不能标记为 completed / success）
                # 逐行失败不计入 errors（避免千行错误撑爆日志），必须单独看
                # failed_records；否则“1000 条全失败”仍会返回 success=True。
                result_success = not result["errors"] and result["failed_records"] == 0
                sync_log.status = "completed" if result_success else "failed"
                sync_log.total_records = result["total_records"]
                sync_log.success_records = result["success_records"]
                sync_log.failed_records = result["failed_records"]
                sync_log.conflicts_count = len(result["conflicts"])
                sync_log.completed_at = datetime.now(timezone.utc)
                sync_log.details = result
                safe_commit(db, self.logger)

                result["success"] = result_success
                result["sync_log_id"] = sync_log.id
                result["message"] = "数据导入成功" if result_success else "数据导入完成，但存在失败项"

                self.logger.info("data_imported: %s", result)
                return result

        except HTTPException:
            # 解压体积闸门（413）需原样透传给客户端，不能被下面的兜底统一降级成
            # BusinessLogicError —— 否则前端只看到「数据导入失败」，分不清是包太大
            # 还是数据结构有问题，运维无从下手。
            raise
        except Exception as e:
            self.logger.error(f"导入数据失败: {str(e)}")
            raise BusinessLogicError(f"数据导入失败: {str(e)}")

    @staticmethod
    def _read_import_package_sync(package_path: Path) -> Dict[str, Any]:
        """同步解析数据包（由 ``_load_import_package`` 派发到 worker 线程执行）。

        两点加固：
        1. **解压体积闸门**：先按 ``ZipInfo.file_size`` 总量预检，压缩炸弹在
           ``json.loads`` 之前就被 413 拦下，不会先耗尽内存；
        2. **限长读取**：走 ``read_zip_member`` 而非 ``zf.open(...).read()``，
           单成员声明体积也做二次预检。
        """
        with zipfile.ZipFile(package_path, "r") as zipf:
            ensure_zip_within_limit(zipf, _MAX_DATA_PACKAGE_UNCOMPRESSED_BYTES)
            raw = read_zip_member(zipf, "data.json", _MAX_DATA_PACKAGE_UNCOMPRESSED_BYTES)
        return json.loads(raw.decode("utf-8"))

    async def _load_import_package(self, package_path: Path) -> Dict[str, Any]:
        """加载导入数据包。

        IO/CPU 密集型（zip 解压 + 全量 JSON 解析）统一移入线程池：此前直接在
        事件循环线程内同步执行，一次大包导入会让**全部并发请求（含登录、前端轮询）
        无响应**，直到解析结束。
        """
        try:
            return await run_in_thread(self._read_import_package_sync, package_path)
        except HTTPException:
            # 体积闸门语义（413）必须透传：若被下面的兜底吞掉会退化成"空包"，
            # 调用方只看到"数据包格式错误"，超限真因被完全掩盖。
            raise
        except Exception as e:
            self.logger.error(f"加载数据包失败: {str(e)}")
            return {}

    async def _import_table_data(
        self,
        db: Session,
        table_name: str,
        records: List[Dict[str, Any]],
        strategy: str,
        sync_log_id: int,
    ) -> Dict[str, Any]:
        """导入表数据。

        W2-T7：逐条 SAVEPOINT（与 ``data_package_service`` 的批量导入同模式）——
        单条记录失败只回滚该条的部分写入并计入 ``failed``，同一会话的后续记录不受
        影响（此前裸 SQL 失败后无回滚点，失败条目的部分写入会被末尾 commit 固化）。
        """
        safe_table = self._validate_table_name(table_name)
        result: Dict[str, Any] = {
            "total": len(records), "success": 0, "failed": 0,
            "inserted": 0, "updated": 0, "skipped": 0, "conflicts": [],
        }

        for record in records:
            try:
                with db.begin_nested():
                    # 检查记录是否存在
                    record_id = record.get("id")
                    if record_id:
                        existing = db.execute(
                            text(f"SELECT * FROM {safe_table} WHERE id = :id"),  # nosec B608 - safe_table 已白名单校验
                            {"id": record_id},
                        ).fetchone()

                        if existing:
                            # 处理冲突
                            if strategy == "skip":
                                # skip 表示“没有写入”，不能计入 success；
                                # 否则回执把跳过行伪装成成功写入。
                                result["skipped"] += 1
                                continue
                            elif strategy == "overwrite":
                                # 更新记录
                                await self._update_record(db, table_name, record)
                                result["success"] += 1
                                result["updated"] += 1
                            elif strategy == "manual":
                                # 记录冲突
                                conflict = DataConflict(
                                    sync_log_id=sync_log_id,
                                    table_name=table_name,
                                    record_id=str(record_id),
                                    conflict_type="duplicate",
                                    local_data=dict(existing._mapping),
                                    import_data=record,
                                    resolution="pending",
                                )
                                db.add(conflict)
                                result["conflicts"].append(
                                    {
                                        "table": table_name,
                                        "record_id": record_id,
                                        "type": "duplicate",
                                    }
                                )
                                result["success"] += 1
                            else:
                                # merge（智能合并）：仅当导入记录更新时覆盖，语义与加密包
                                # 路径 _import_table_data_enhanced 的 merge 分支一致。
                                # 历史缺陷：本分支缺失且无 else 兜底，而前端数据同步页的
                                # **默认策略就是 merge**（"智能合并（推荐）"）—— 已存在
                                # 记录既不被更新也不计入 success/failed/conflicts，接口却
                                # 返回"导入成功"，且 total != success + failed，冲突数据
                                # 静默不生效。未知策略同样落此分支并计入 success。
                                existing_dict = dict(existing._mapping)
                                if self._should_update_record(existing_dict, record):
                                    await self._update_record(db, table_name, record)
                                    result["updated"] += 1
                                result["success"] += 1
                        else:
                            # 插入新记录
                            await self._insert_record(db, table_name, record)
                            result["success"] += 1
                            result["inserted"] += 1
                    else:
                        # 没有ID，直接插入
                        await self._insert_record(db, table_name, record)
                        result["success"] += 1
                        result["inserted"] += 1

            except Exception as e:
                self.logger.error(f"导入记录失败: {str(e)}")
                result["failed"] += 1

        safe_commit(db, self.logger)
        return result

    @staticmethod
    def _sanitize_column_name(col: str) -> str:
        """
        校验列名只含安全字符（字母、数字、下划线），防止列名注入。
        非法列名会抛出 ValueError。
        """
        if not _TABLE_NAME_PATTERN.match(col):
            raise ValueError(f"非法的列名: {col!r}")
        return col

    @staticmethod
    def _validate_table_name(table_name: str) -> str:
        """
        校验表名在白名单中，防止 SQL 注入。
        非法表名抛出 ValueError。
        """
        if not _TABLE_NAME_PATTERN.match(table_name):
            raise ValueError(f"非法的表名: {table_name!r}")
        if table_name not in _ALLOWED_TABLES:
            raise ValueError(f"表名不在允许列表中: {table_name!r}")
        return table_name

    @staticmethod
    def _resolve_table(table_name: str):
        """表名 → 模型元数据 Table（写入走列类型绑定，不再裸拼 SQL）。

        白名单里的历史幽灵名（如 ``update_logs``/``attachments``）没有模型元数据，
        这里显式失败让该条计入 failed —— 而不是把裸 SQL 打到不存在的表上。
        """
        from app.models import Base

        table = Base.metadata.tables.get(table_name)
        if table is None:
            raise ValueError(f"未找到表 {table_name} 的模型元数据")
        return table

    @staticmethod
    def _parse_datetime(value: str):
        """ISO 时间字符串 → naive UTC datetime；无法解析时原样返回（由列绑定器报错）。

        库内时间列为 naive UTC 墙钟（``UtcDateTime`` 口径），故带偏移的字符串先
        换算到 UTC 再去时区，保证与既有行可比。
        """
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return value
        if parsed.tzinfo is not None:
            return parsed.astimezone(timezone.utc).replace(tzinfo=None)
        return parsed

    @classmethod
    def _coerce_datetime_values(cls, table, payload: Dict[str, Any]) -> Dict[str, Any]:
        """把导出记录里的时间字符串转为 datetime。

        导出侧走 raw ``SELECT``（不经类型处理），时间列是 ISO 字符串；而类型化
        INSERT/UPDATE 绑定到 SQLite 时间列**只接受 datetime/date** —— 不转换会让
        每条带 created_at/updated_at 的记录整条失败。
        """
        coerced = {}
        for key, value in payload.items():
            column = table.c.get(key)
            if isinstance(value, str) and column is not None and is_datetime_type(column.type):
                value = cls._parse_datetime(value)
            coerced[key] = value
        return coerced

    # ── 上报台账跨机传递（W27，W26-P0-6）────────────────────────────────
    #
    # 为什么不能像普通表那样直接塞进 data 清单：
    #   data_reports 的 6 个外键（source_org_id / target_org_id → organizations、
    #   submitted_by / reviewed_by / created_by → users、package_id → data_packages）
    #   指向**本机自增 ID**。目标机同一组织/用户是不同 ID，直接搬行会 FK 违约
    #   或被错绑到别人名下。
    #
    # 做法：导出时把 ID 换成**跨机稳定标识**（组织编码 = 行政区划代码，见 v1.16.4；
    # 用户用 username），导入端解析回本机 ID。report_code 是 UNIQUE 业务键，天然幂等。
    # 无法解析的行（目标机没有该组织/用户）跳过并记日志 —— 台账是审计材料，
    # 宁可少一条也不要绑错人。

    def _export_report_ledger(self, db: Session, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        """导出规范化上报台账（组织编码 + 用户名，不含本地 ID）。

        台账是整库同步包的一部分，历史上直接 ``.all()``：大库（十万级上报）会
        在内存里一次性物化整表并撑爆包体。这里加上限并显式截断告警，宁可少导
        也不 OOM；需要完整台账时应分批同步。
        """
        from app.models.data_report import DataReport
        from app.models.organization import Organization
        from app.models.user import User

        cap = int(limit if limit is not None else _REPORT_LEDGER_EXPORT_LIMIT)
        org_codes = {o.id: o.code for o in db.query(Organization).all()}
        usernames = {u.id: u.username for u in db.query(User).all()}

        # 按自增 id 升序取固定前缀：无 order_by 时 SQLite 虽通常按 rowid 返回，
        # 但不保证；分页分批同步必须有确定顺序，否则每次取到的都可能是同一批。
        reports = db.query(DataReport).order_by(DataReport.id.asc()).limit(cap + 1).all()
        self._last_report_ledger_meta = {
            "limit": cap,
            "total": len(reports),
            "exported": min(len(reports), cap),
            "truncated": len(reports) > cap,
        }
        if len(reports) > cap:
            self.logger.warning(
                "上报台账超过导出上限 %d 条，本次仅导出前 %d 条；请分批同步", cap, cap
            )
            reports = reports[:cap]

        rows: List[Dict[str, Any]] = []
        for rep in reports:
            rows.append({
                "report_code": rep.report_code,
                "source_org_code": org_codes.get(rep.source_org_id),
                "target_org_code": org_codes.get(rep.target_org_id),
                "status": rep.status,
                "title": rep.title,
                "report_type": rep.report_type,
                "description": rep.description,
                "comment": rep.comment,
                "rejection_reason": rep.rejection_reason,
                "deadline": rep.deadline.isoformat() if rep.deadline else None,
                "submitted_at": rep.submitted_at.isoformat() if rep.submitted_at else None,
                "submitted_by_username": usernames.get(rep.submitted_by),
                "reviewed_at": rep.reviewed_at.isoformat() if rep.reviewed_at else None,
                "reviewed_by_username": usernames.get(rep.reviewed_by),
                "created_at": rep.created_at.isoformat() if rep.created_at else None,
            })
        return rows

    def _apply_report_ledger(self, db: Session, import_data: Dict[str, Any], result: Dict[str, Any]) -> None:
        """把包内 `report_ledger` 应用到本机（失败**不阻断**整包导入）。

        台账是审计材料：它的导入失败应记进 ``result["errors"]`` 让用户看到，
        但不应让整包业务数据回滚 —— 否则一个坏台账行会拖垮整次同步。
        抽成独立方法是为了让"失败分支"可被单测直接命中（原先内联在
        ``import_package`` 里，只有完整跑一次包导入才能覆盖）。
        """
        ledger = import_data.get("report_ledger")
        if not ledger:
            return
        try:
            result["report_ledger_applied"] = self._import_report_ledger(db, ledger)
        except Exception as e:
            error_msg = f"导入上报台账失败: {e}"
            result["errors"].append(error_msg)
            self.logger.error(error_msg)

    def _import_report_ledger(self, db: Session, rows: List[Dict[str, Any]]) -> int:
        """把规范化台账解析回本机 ID 并 upsert（按 report_code 幂等）。返回应用条数。"""
        from datetime import datetime as _dt

        from app.models.data_report import DataReport
        from app.models.organization import Organization
        from app.models.user import User

        if not rows:
            return 0
        org_ids = {o.code: o.id for o in db.query(Organization).all() if o.code}
        user_ids = {u.username: u.id for u in db.query(User).all()}

        def _dt_or_none(value):
            if not value:
                return None
            try:
                return _dt.fromisoformat(str(value))
            except ValueError:
                return None

        applied = 0
        # 批量预取既有台账：原实现逐行 query(report_code).first()，N 条台账 = N 次
        # 往返。按 500 一批（SQLite 变量上限 999）预取后在内存比对。
        existing_map: Dict[str, Any] = {}
        codes = [
            str(row.get("report_code"))
            for row in rows
            if isinstance(row, dict) and row.get("report_code")
        ]
        for i in range(0, len(codes), 500):
            chunk = codes[i : i + 500]
            for obj in db.query(DataReport).filter(DataReport.report_code.in_(chunk)).all():
                existing_map[obj.report_code] = obj
        for row in rows:
            if not isinstance(row, dict):
                continue
            code = row.get("report_code")
            src_code = row.get("source_org_code")
            dst_code = row.get("target_org_code")
            if not code or not src_code or not dst_code:
                self.logger.warning("上报台账跳过（缺 report_code/组织编码）: %r", row)
                continue
            src_id = org_ids.get(src_code)
            dst_id = org_ids.get(dst_code)
            if src_id is None or dst_id is None:
                self.logger.warning(
                    "上报台账跳过（本机缺组织编码 %s / %s，report_code=%s）",
                    src_code, dst_code, code,
                )
                continue

            existing = existing_map.get(code)
            target_obj = existing or DataReport(report_code=code)
            target_obj.source_org_id = src_id
            target_obj.target_org_id = dst_id
            target_obj.status = row.get("status") or target_obj.status or "pending"
            target_obj.title = row.get("title")
            target_obj.report_type = row.get("report_type")
            target_obj.description = row.get("description")
            target_obj.comment = row.get("comment")
            target_obj.rejection_reason = row.get("rejection_reason")
            target_obj.deadline = _dt_or_none(row.get("deadline"))
            target_obj.submitted_at = _dt_or_none(row.get("submitted_at"))
            target_obj.submitted_by = user_ids.get(row.get("submitted_by_username"))
            target_obj.reviewed_at = _dt_or_none(row.get("reviewed_at"))
            target_obj.reviewed_by = user_ids.get(row.get("reviewed_by_username"))
            if existing is None:
                db.add(target_obj)
            applied += 1
        db.flush()
        self.logger.info("上报台账导入：应用 %d 条", applied)
        return applied

    async def _insert_record(self, db: Session, table_name: str, record: Dict[str, Any]):
        """插入记录（W2-T7：类型化 INSERT，列类型/sync_version 默认值由元数据保证）。"""
        safe_table = self._validate_table_name(table_name)
        for key in record:
            self._sanitize_column_name(key)
        table = self._resolve_table(safe_table)
        db.execute(insert(table).values(**self._coerce_datetime_values(table, record)))

    async def _update_record(self, db: Session, table_name: str, record: Dict[str, Any]):
        """更新记录（W2-T7：类型化 UPDATE + sync_version SQL 层原子自增）。

        导入包里的 sync_version 是**源机**版本号（多数情况下 ≤ 本机），直接写入会
        让本机版本号回退 —— 增量导出按 ``sync_version > since`` 过滤时漏行。这里
        丢弃包内值、以本机当前值 +1 落库，与 ``models/base`` 的批量更新钩子同语义。
        """
        record_id = record.pop("id")
        for key in record:
            self._sanitize_column_name(key)
        payload = dict(record)
        record["id"] = record_id  # 恢复调用方字典（resolve_conflict 复用同一对象）
        table = self._resolve_table(self._validate_table_name(table_name))
        payload = self._coerce_datetime_values(table, payload)
        if "sync_version" in table.c:
            payload["sync_version"] = table.c.sync_version + 1
        db.execute(update(table).where(table.c.id == record_id).values(**payload))

    async def get_conflicts(self, sync_log_id: int) -> List[Dict[str, Any]]:
        """获取冲突列表"""
        with self._get_db_context() as db:
            conflicts = (
                db.query(DataConflict)
                .filter(
                    DataConflict.sync_log_id == sync_log_id,
                    DataConflict.resolved == False,  # noqa: E712
                )
                .all()
            )

            return [
                {
                    "id": c.id,
                    "table_name": c.table_name,
                    "record_id": c.record_id,
                    "conflict_type": c.conflict_type,
                    "local_data": c.local_data,
                    "import_data": c.import_data,
                    "created_at": c.created_at.isoformat(),
                }
                for c in conflicts
            ]

    async def resolve_conflict(
        self,
        conflict_id: int,
        resolution: str,  # keep_local/use_import/merge
        merged_data: Optional[Dict[str, Any]] = None,
        user_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """解决冲突"""
        with self._get_db_context() as db:
            conflict = db.query(DataConflict).filter(DataConflict.id == conflict_id).first()
            if not conflict:
                raise BusinessLogicError("冲突记录不存在")

            # 应用解决方案
            if resolution == "keep_local":
                # 保持本地数据，不做任何操作
                pass
            elif resolution == "use_import":
                # 使用导入数据
                await self._update_record(db, conflict.table_name, conflict.import_data)
            elif resolution == "merge":
                # 使用合并后的数据
                if not merged_data:
                    raise BusinessLogicError("合并数据不能为空")
                await self._update_record(db, conflict.table_name, merged_data)
                conflict.merged_data = merged_data

            # 更新冲突记录
            conflict.resolution = resolution
            conflict.resolved = True
            conflict.resolved_at = datetime.now(timezone.utc)
            conflict.resolved_by = user_id
            safe_commit(db, self.logger)

            return {"success": True, "message": "冲突已解决"}

    async def export_encrypted(
        self,
        export_type: str = "full",  # full/selective
        tables: Optional[List[str]] = None,
        password: str = None,
        since: Optional[datetime] = None,
        user_id: Optional[int] = None,
        user_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        导出加密数据包（.rrs 格式）

        Args:
            export_type: 导出类型（full=完整导出, selective=选择性导出）
            tables: 要导出的表列表（仅在 selective 模式下使用）
            password: 加密密码
            since: 起始时间（增量导出）
            user_id: 用户ID
            user_name: 用户名

        Returns:
            导出结果
        """
        try:
            if not password:
                raise BusinessLogicError("密码不能为空")

            if len(password) < 8:
                raise BusinessLogicError("密码长度至少为8位")

            export_time = datetime.now(timezone.utc)
            # 秒级时间戳不足以区分同秒并发（双击导出 / 两管理员同时点）：此前包名无
            # 随机后缀，两个请求写同一 zip 路径，后者 "w" 截断前者，两条 DataSyncLog
            # 指向同一文件、先完成者被覆盖。追加短 uuid 消除碰撞（与
            # backup_service.create_backup 的既有做法一致）。
            package_name = (
                f"export_{export_time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
            )

            self.logger.info(f"开始导出加密数据包: {package_name}")

            with self._get_db_context() as db:
                # 确定要导出的表
                if export_type == "full":
                    tables_to_export = list(self.syncable_tables.keys())
                else:
                    tables_to_export = tables or []

                # 准备导出数据
                export_data = {}
                total_records = 0
                export_errors: Dict[str, str] = {}

                for table_name in tables_to_export:
                    if table_name not in self.syncable_tables:
                        continue

                    try:
                        # 直接用同步实现：export_encrypted 由端点整体放入工作线程，
                        # 同一 Session 必须留在同一线程，不能逐表再切线程复用。
                        records = self._export_table_data(db, table_name, since)
                        export_data[table_name] = records
                        total_records += len(records)
                        self.logger.info(f"表 {table_name} 导出 {len(records)} 条记录")
                    except Exception as e:
                        # 缺表的包在目标机就是“静默丢数据”，不能继续产出完整包。
                        export_errors[table_name] = str(e)
                        self.logger.error(f"导出表 {table_name} 失败: {str(e)}")

                if export_errors:
                    raise BusinessLogicError(
                        "数据导出不完整，已中止：" + "；".join(
                            f"{table}={error}" for table, error in export_errors.items()
                        )
                    )

                # 准备元数据
                metadata = {
                    "package_name": package_name,
                    "export_type": export_type,
                    "exported_at": export_time.isoformat(),
                    "since": since.isoformat() if since else None,
                    "tables": tables_to_export,
                    "total_records": total_records,
                    "version": "1.0.0",
                }

                # 加密并创建 .rrs 文件 (AES-256-GCM + PBKDF2-SHA256)
                package_path = self.current_sync_dir() / f"{package_name}.rrs"
                package_data = {
                    "metadata": metadata,
                    "data": export_data,
                }
                # 加密打包是纯 CPU 重活（PBKDF2-SHA256 迭代 600k 次 + 全量 AES-GCM），
                # 跑在事件循环上会让导出期间全站请求排队，必须移入线程池。
                await run_in_thread(
                    create_encrypted_package,
                    data=package_data,
                    output_path=str(package_path),
                    password=password,
                    signing_key=getattr(settings, "SYNC_PACKAGE_SIGNING_KEY", ""),
                )

                # 计算文件哈希（分块读取：既避免整包进内存，也避免阻塞事件循环）
                file_hash = await run_in_thread(_sha256_of_file, package_path)
                file_size = package_path.stat().st_size

                # 保存导出记录
                sync_log = DataSyncLog(
                    sync_type="export",
                    status="completed",
                    package_name=package_name,
                    package_path=str(package_path),
                    since_time=since,
                    modules=tables_to_export,
                    include_files=False,
                    total_records=total_records,
                    success_records=total_records,
                    user_id=user_id,
                    user_name=user_name,
                    started_at=export_time,
                    completed_at=datetime.now(timezone.utc),
                    details={
                        "export_type": export_type,
                        "file_hash": file_hash,
                        "file_size": file_size,
                        "encrypted": True,
                        "tables": {k: len(v) for k, v in export_data.items()},
                    },
                )
                db.add(sync_log)
                safe_commit(db, self.logger)

                result = {
                    "success": True,
                    "package_name": package_name,
                    "package_path": str(package_path),
                    "total_records": total_records,
                    "exported_at": export_time.isoformat(),
                    "size": file_size,
                    "file_hash": file_hash,
                    "message": "数据导出成功",
                }

                self.logger.info("encrypted_data_exported: %s", result)
                return result

        except Exception as e:
            self.logger.error(f"导出加密数据失败: {str(e)}")
            raise BusinessLogicError(f"数据导出失败: {str(e)}")

    async def import_encrypted(
        self,
        package_path: str,
        password: str,
        strategy: str = "merge",  # skip/overwrite/merge
        user_id: Optional[int] = None,
        user_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        导入加密数据包（.rrs 格式）

        Args:
            package_path: 数据包文件路径
            password: 解密密码
            strategy: 合并策略
            user_id: 用户ID
            user_name: 用户名

        Returns:
            导入结果
        """
        try:
            self.logger.info(f"开始导入加密数据包: {package_path}")

            package_file = Path(package_path)
            if not package_file.exists():
                raise BusinessLogicError("数据包文件不存在")

            # 读取并解密文件 (AES-256-GCM + PBKDF2-SHA256)
            try:
                # 解密与读包同属同步重活（PBKDF2 600k 次 + 整包读入/解密），
                # 跑在事件循环上会让导入期间全站请求排队，必须移入线程池。
                package_data = await run_in_thread(
                    extract_encrypted_package,
                    str(package_file),
                    password,
                    public_key=getattr(settings, "SYNC_PACKAGE_PUBKEY", ""),
                    allow_unsigned=getattr(settings, "SYNC_PACKAGE_ALLOW_UNSIGNED", False),
                )
            except ValueError as e:
                raise BusinessLogicError(str(e))

            metadata = package_data.get("metadata", {})
            import_data = package_data.get("data", {})
            package_name = metadata.get("package_name", "unknown")

            with self._get_db_context() as db:
                sync_log = DataSyncLog(
                    sync_type="import",
                    status="processing",
                    package_name=package_name,
                    package_path=package_path,
                    conflict_strategy=strategy,
                    user_id=user_id,
                    user_name=user_name,
                    started_at=datetime.now(timezone.utc),
                )
                db.add(sync_log)
                safe_commit(db, self.logger)
                db.refresh(sync_log)

                # 导入数据
                result = {
                    "success": False,
                    "package_name": package_name,
                    "imported_at": datetime.now(timezone.utc).isoformat(),
                    "total_records": 0,
                    "success_records": 0,
                    "failed_records": 0,
                    "inserted_count": 0,
                    "updated_count": 0,
                    "skipped_count": 0,
                    "conflicts": [],
                    "errors": [],
                }

                for table_name, records in import_data.items():
                    if table_name not in self.syncable_tables:
                        continue

                    try:
                        import_result = await self._import_table_data_enhanced(
                            db, table_name, records, strategy, cast(int, sync_log.id)
                        )
                        result["total_records"] += import_result["total"]
                        result["success_records"] += import_result["success"]
                        result["failed_records"] += import_result["failed"]
                        result["inserted_count"] += import_result["inserted"]
                        result["updated_count"] += import_result["updated"]
                        result["skipped_count"] += import_result["skipped"]
                        result["conflicts"].extend(import_result["conflicts"])

                    except Exception as e:
                        error_msg = f"导入表 {table_name} 失败: {str(e)}"
                        result["errors"].append(error_msg)
                        self.logger.error(error_msg)

                # 更新同步日志（逐表错误必须反映到 success 与日志状态）
                # 逐行失败不计入 errors（避免千行错误撑爆日志），必须单独看
                # failed_records；否则“1000 条全失败”仍会返回 success=True。
                result_success = not result["errors"] and result["failed_records"] == 0
                sync_log.status = "completed" if result_success else "failed"
                sync_log.total_records = result["total_records"]
                sync_log.success_records = result["success_records"]
                sync_log.failed_records = result["failed_records"]
                sync_log.conflicts_count = len(result["conflicts"])
                sync_log.completed_at = datetime.now(timezone.utc)
                sync_log.details = result
                safe_commit(db, self.logger)

                result["success"] = result_success
                result["sync_log_id"] = sync_log.id
                result["message"] = "数据导入成功" if result_success else "数据导入完成，但存在失败项"

                self.logger.info("encrypted_data_imported: %s", result)
                return result

        except Exception as e:
            self.logger.error(f"导入加密数据失败: {str(e)}")
            raise BusinessLogicError(f"数据导入失败: {str(e)}")

    async def _import_table_data_enhanced(
        self,
        db: Session,
        table_name: str,
        records: List[Dict[str, Any]],
        strategy: str,
        sync_log_id: int,
    ) -> Dict[str, Any]:
        """
        增强的表数据导入（支持智能合并）

        Args:
            db: 数据库会话
            table_name: 表名
            records: 记录列表
            strategy: 合并策略
            sync_log_id: 同步日志ID

        Returns:
            导入统计
        """
        result: Dict[str, Any] = {
            "total": len(records),
            "success": 0,
            "failed": 0,
            "inserted": 0,
            "updated": 0,
            "skipped": 0,
            "conflicts": [],
        }

        safe_table = self._validate_table_name(table_name)

        for record in records:
            try:
                with db.begin_nested():
                    record_id = record.get("id")
                    if record_id:
                        # 检查记录是否存在
                        existing = db.execute(
                            text(f"SELECT * FROM {safe_table} WHERE id = :id"),  # nosec B608 - safe_table 已白名单校验
                            {"id": record_id},
                        ).fetchone()

                        if existing:
                            # 记录存在，根据策略处理
                            if strategy == "skip":
                                result["skipped"] += 1
                            elif strategy == "overwrite":
                                await self._update_record(db, table_name, record)
                                result["updated"] += 1
                                result["success"] += 1
                            elif strategy == "merge":
                                # 智能合并：比较时间戳
                                existing_dict = dict(existing._mapping)
                                should_update = self._should_update_record(existing_dict, record)
                                if should_update:
                                    await self._update_record(db, table_name, record)
                                    result["updated"] += 1
                                else:
                                    result["skipped"] += 1
                                    continue
                                result["success"] += 1
                        else:
                            # 记录不存在，插入
                            await self._insert_record(db, table_name, record)
                            result["inserted"] += 1
                            result["success"] += 1
                    else:
                        # 没有ID，直接插入
                        await self._insert_record(db, table_name, record)
                        result["inserted"] += 1
                        result["success"] += 1

            except Exception as e:
                self.logger.error(f"导入记录失败: {str(e)}")
                result["failed"] += 1

        safe_commit(db, self.logger)
        return result

    @staticmethod
    def _normalize_record_time(value: Any) -> Optional[datetime]:
        """把记录里的时间字段归一为 aware UTC；无法解析返回 ``None``。

        三个来源形态不同，必须先归一：
        - raw ``text()`` 查询（``SELECT * FROM ...``）返回的是**字符串**（pysqlite
          默认未开 ``detect_types``）——这是本方法存在的根因；
        - 导入包的 JSON 值是字符串；
        - ORM 路径给的是 aware ``datetime``。

        历史缺陷：直接 ``imported_time > existing_time`` 会因 ``datetime > str``
        抛 ``TypeError``，被外层 ``except Exception`` 吞成一条 warning 后**恒返回
        False** —— 加密包的"智能合并"因此永不更新本地记录（静默降级为 skip）。
        同类归一化在 ``utils/smart_conflict_resolver.py`` 已有先例。
        """
        if value is None:
            return None
        if isinstance(value, datetime):
            parsed = value
        elif isinstance(value, str):
            try:
                parsed = datetime.fromisoformat(value)
            except ValueError:
                return None
        else:
            return None
        # 库内与包内时间均为 UTC 墙钟（naive），故 naive 一律按 UTC 解释
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    def _should_update_record(self, existing: Dict[str, Any], imported: Dict[str, Any]) -> bool:
        """
        判断是否应该更新记录（基于时间戳）

        Args:
            existing: 现有记录
            imported: 导入记录

        Returns:
            是否应该更新
        """
        # 如果导入记录有 updated_at 字段，比较时间戳
        if "updated_at" in imported and "updated_at" in existing:
            imported_time = self._normalize_record_time(imported["updated_at"])
            existing_time = self._normalize_record_time(existing["updated_at"])
            if imported_time is not None and existing_time is not None:
                return imported_time > existing_time

        # 默认不更新（字段缺失或时间无法解析）
        return False


# 创建全局实例
data_sync_service = DataSyncService()
