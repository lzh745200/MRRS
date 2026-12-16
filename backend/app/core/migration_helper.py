"""数据库迁移辅助函数。

从 app.main 提取，消除服务层（version_service.py）对应用入口点的反向依赖。
这些函数是纯基础设施代码，不包含业务逻辑。
"""

import os
import logging

from sqlalchemy import inspect as sa_inspect
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

logger = logging.getLogger(__name__)


def _sqlite_col_spec(col):
    """根据 SQLAlchemy Column 推断 SQLite 列类型和 DEFAULT 子句。

    Returns:
        (sqlite_type, default_clause) - 例如 ("INTEGER", "DEFAULT 0")
    """
    t = str(col.type).upper()

    # 类型映射
    if "INT" in t or "BOOL" in t:
        stype = "INTEGER"
    elif "FLOAT" in t or "REAL" in t or "NUMERIC" in t:
        stype = "REAL"
    else:
        # DATE, DATETIME, JSON, VARCHAR, TEXT, ENUM 等在 SQLite 中均用 TEXT
        stype = "TEXT"

    # 推断 DEFAULT 值
    default_clause = ""
    # 优先使用模型 default（ColumnDefault）
    if (
        col.default is not None
        and hasattr(col.default, "arg")
        and col.default.arg is not None
        and not callable(col.default.arg)
    ):
        raw = col.default.arg
        if isinstance(raw, bool):
            default_clause = f"DEFAULT {1 if raw else 0}"
        elif isinstance(raw, (int, float)):
            default_clause = f"DEFAULT {raw}"
        elif isinstance(raw, str):
            escaped = raw.replace("'", "''")
            default_clause = f"DEFAULT '{escaped}'"
    elif col.server_default is not None:
        # 注意: SQLite ALTER TABLE ADD COLUMN 不支持非常量 DEFAULT
        # (CURRENT_TIMESTAMP 会报错 "Cannot add a column with non-constant default")
        # 对于 server_default=func.now() 这类情况，跳过 DEFAULT，
        # ORM 层的 default=_utcnow 会为新行自动赋值。
        pass
    elif not col.nullable:
        # nullable=False 但没有显式 default → 给一个类型感知的零值
        if stype == "INTEGER":
            default_clause = "DEFAULT 0"
        elif stype == "REAL":
            default_clause = "DEFAULT 0"
        else:
            default_clause = "DEFAULT ''"

    return stype, default_clause


def _migrate_table_columns(engine, inspector, table_name, table):
    """为单张已存在的表补齐缺失列，返回 ``(added, failed)`` 计数。

    只吞掉「预期内」的列级异常（与历史行为一致）；未知异常交给调用方，
    由 ``migrate_missing_columns`` 按 strict 语义决定重抛还是记失败。
    """
    db_cols = {c["name"] for c in inspector.get_columns(table_name)}
    model_cols = {c.name for c in table.columns}
    missing = model_cols - db_cols
    if not missing:
        return 0, 0
    logger.info(
        "Schema migration: table [%s] has %d missing column(s): %s",
        table_name,
        len(missing),
        sorted(missing),
    )
    added = 0
    failed = 0
    with engine.connect() as conn:
        for col_name in sorted(missing):
            try:
                col = table.c[col_name]
                stype, default_clause = _sqlite_col_spec(col)
                # SQLite: nullable=False 列必须有 DEFAULT 才能 ADD COLUMN
                not_null = ""
                if not col.nullable and default_clause:
                    not_null = "NOT NULL "
                ddl = (
                    f"ALTER TABLE [{table_name}] ADD COLUMN [{col_name}] "
                    f"{stype} {not_null}{default_clause}"
                ).rstrip()
                conn.execute(text(ddl))
                added += 1
                default_info = f" {default_clause}" if default_clause else ""
                logger.info(
                    "Schema migration: [AUTO-ADD] %s.%s (%s%s)",
                    table_name,
                    col_name,
                    stype,
                    default_info,
                )
            except (ValueError, TypeError, AttributeError, SQLAlchemyError) as col_err:
                failed += 1
                logger.warning(
                    "Schema migration: failed to add %s.%s: %s",
                    table_name,
                    col_name,
                    col_err,
                )
        conn.commit()
    return added, failed


def migrate_missing_columns(engine, model_base, strict=False):
    """检测列差异并自动添加缺失列 [DEPRECATED: 逐步迁移到纯 Alembic]

    ⚠️ 生产环境警告：此函数在启动时执行自动 DDL，存在风险。
    请尽快完成 Alembic 迁移迁移后，通过环境变量 DISABLE_AUTO_MIGRATION=1 禁用此函数。

    推荐迁移路径：新增字段后先生成 Alembic 迁移脚本，而非依赖此自动补齐。

    Args:
        engine: SQLAlchemy engine。
        model_base: 声明式模型基类（读取 ``metadata.tables``）。
        strict: 默认 ``False``，保持历史 best-effort 行为（失败仅告警、返回 None）。
            ``True`` 时：``DISABLE_AUTO_MIGRATION=1``、inspector 创建/检查失败、
            任一列或表补列失败，均抛 ``RuntimeError``。**凡随后要 stamp head
            （记录 schema 版本）的调用方必须传 strict=True**，否则补列失败/被禁用
            的库会被永久标成 head，之后升级也不会再补列（2026-12-16 审计 HIGH）。

    改进点：
    - 为 Boolean/Integer/Numeric 列添加 DEFAULT 值，确保已有行获得合理默认值
    - 对 nullable=False 且有默认值的列添加 NOT NULL DEFAULT 约束
    """
    if os.getenv("DISABLE_AUTO_MIGRATION", "").strip() == "1":
        logger.info("DISABLE_AUTO_MIGRATION=1，跳过自动列补齐（请使用 Alembic 迁移）")
        if strict:
            raise RuntimeError(
                "DISABLE_AUTO_MIGRATION=1 禁用了自动补列，无法确认存量表 schema 与当前模型一致；"
                "拒绝继续（不能把未经补列校验的库 stamp 为 alembic head）"
            )
        return

    try:
        inspector = sa_inspect(engine)
    except Exception as e:
        logger.warning("Schema migration: failed to create inspector: %s", e)
        if strict:
            raise RuntimeError(f"Schema migration: failed to create inspector: {e}") from e
        return

    total_added = 0
    total_failed = 0
    table_failures = 0
    for table_name, table in model_base.metadata.tables.items():
        try:
            if not inspector.has_table(table_name):
                continue
            added, failed = _migrate_table_columns(engine, inspector, table_name, table)
            total_added += added
            total_failed += failed
        except (ValueError, TypeError, KeyError, SQLAlchemyError) as tbl_err:
            table_failures += 1
            logger.warning(
                "Schema migration: error processing table %s: %s",
                table_name,
                tbl_err,
            )
        except Exception as tbl_err:  # noqa: BLE001 - inspector/表处理异常；strict 时转 RuntimeError
            if not strict:
                raise
            table_failures += 1
            logger.warning(
                "Schema migration: error processing table %s: %s",
                table_name,
                tbl_err,
            )

    if total_added or total_failed or table_failures:
        logger.info(
            "Schema migration summary: %d column(s) added, %d failed, %d table(s) failed",
            total_added,
            total_failed,
            table_failures,
        )
    else:
        logger.info("Schema migration: all tables up to date, no columns to add")

    if strict and (total_failed or table_failures):
        raise RuntimeError(
            "Schema migration incomplete: %d column(s) added, %d failed, %d table(s) failed"
            % (total_added, total_failed, table_failures)
        )
