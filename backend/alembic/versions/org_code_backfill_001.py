"""backfill organizations.code for empty-code organizations (v1.19.12)

Revision ID: org_code_backfill_001
Revises: perf_link_deadline_indexes_001

只处理 ``code IS NULL OR TRIM(code) = ''`` 的组织：
- 仅用在途账号包（无回执）中经权威校验的目标区划码，唯一匹配同名空码组织回填；
- 冲突、无唯一证据或历史非法/非规范的非空码均不猜改，保留原值并报告为
  blocking/manual-confirm；不生成随机或占位编码。

回填为一次性数据修复；downgrade 为 no-op，不把已补齐编码回退为空。
"""

import logging

from alembic import op

revision = "org_code_backfill_001"
down_revision = "perf_link_deadline_indexes_001"
branch_labels = None
depends_on = None

logger = logging.getLogger(__name__)


def _backfill_service():
    """懒加载回填服务。

    ``from app.services import org_code_backfill_service`` 会触发
    ``app/services/__init__.py`` 的整包导入（连带 fastapi 等运行期依赖）。
    CI 的 Alembic 迁移健康检查只安装 alembic，顶层导入会让迁移目录解析
    直接失败；因此改为在 upgrade/downgrade 内按需导入。
    """
    from app.services import org_code_backfill_service

    return org_code_backfill_service


def upgrade() -> None:
    backfill_service = _backfill_service()
    bind = op.get_bind()
    if not backfill_service.has_organizations_table(bind):
        logger.warning(
            "组织编码补齐迁移 org_code_backfill_001 跳过：当前数据库缺少 organizations 表。"
            "不创建空表、不猜测或生成编码；请在包含组织表的完整旧库上执行升级。"
        )
        return
    result = backfill_service.run_org_code_backfill(bind, log=logger)
    summary = result.summary()
    logger.info(
        "组织编码补齐迁移 org_code_backfill_001 完成: "
        "空码组织 %s 个，账号包唯一候选回填 %s 个，冲突 %s 条，"
        "待人工确认 %s 个，更新 %s 行。%s",
        result.empty_organizations_before,
        summary["filled_from_pending_account_packages"],
        summary["conflicts"],
        summary["blocking_manual_confirm"],
        summary["organizations_updated"],
        backfill_service.IRREVERSIBLE_NOTE,
    )


def downgrade() -> None:
    # 已回填的编码无法还原原先为 NULL 还是空白，且非空 code 不允许再 UPDATE；
    # 因此回滚只记录说明，不做数据回退。
    backfill_service = _backfill_service()
    logger.info("组织编码补齐迁移 org_code_backfill_001 downgrade: no-op；%s", backfill_service.IRREVERSIBLE_NOTE)
