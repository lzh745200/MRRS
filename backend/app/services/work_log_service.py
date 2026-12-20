"""Work log service -- CRUD operations for work logs."""

from app.models.work_log import WorkLog
from app.core.transaction import safe_commit

_WORKLOG_COLS = {c.name for c in WorkLog.__table__.columns}


class WorkLogService:
    """Service for work log operations."""

    def __init__(self, db):
        self.db = db

    def get_work_logs(self, skip=0, limit=10, **_filters):
        from app.models.work_log import WorkLog

        query = self.db.query(WorkLog)
        total = query.count()
        items = query.order_by(WorkLog.id.desc()).offset(skip).limit(limit).all()
        return items, total

    def get_work_log(self, log_id: int):
        from app.models.work_log import WorkLog

        return self.db.query(WorkLog).filter(WorkLog.id == log_id).first()

    def create_work_log(self, data: dict):
        from app.models.work_log import WorkLog

        log = WorkLog(**data)
        self.db.add(log)
        safe_commit(self.db)
        self.db.refresh(log)
        return log

    def update_work_log(self, log_id: int, data: dict):
        from app.models.work_log import WorkLog

        log = self.db.query(WorkLog).filter(WorkLog.id == log_id).first()
        if log:
            for key, value in data.items():
                if hasattr(log, key):
                    setattr(log, key, value)
            safe_commit(self.db)
        return log

    def delete_work_log(self, log_id: int):
        from app.models.work_log import WorkLog

        log = self.db.query(WorkLog).filter(WorkLog.id == log_id).first()
        if log:
            self.db.delete(log)
            safe_commit(self.db)
        return log


def write_work_log(db, log_type, action, entity_id, entity_name, *, commit: bool = True, **kwargs):
    """Write a work log entry -- used by other services for audit trail.

    Args:
        db: Database session
        log_type: 'project' | 'school' | etc
        action: 'create' | 'update' | 'delete'
        entity_id: ID of the entity being logged
        entity_name: Name of the entity being logged
        commit: 默认 ``True`` —— 独立提交审计记录（适用于主变更已 commit 之后）；
            ``False`` 时只 ``flush``，由调用方在事务边界统一 ``safe_commit`` ——
            多步写操作中途调用必须传 ``False``，否则内置提交会把未完成的业务写入
            提前落库，后续失败无法回滚（R2 事务原子性）。
        **kwargs: user_id, username, detail, etc.
    """
    from datetime import date

    # Build content with all available context (not silently dropped)
    detail = kwargs.pop("detail", "")
    username = kwargs.pop("username", "")
    parts = [f"{action}: {entity_name}"]
    if username:
        parts.append(f"by {username}")
    if detail:
        parts.append(detail)

    # 防御性检查：user_id 列为 NOT NULL，如果 user_id 为 None 则跳过
    # （crash log 中 current_user.id 偶发为 None 导致 IntegrityError）
    user_id = kwargs.get("user_id")
    if user_id is None:
        import logging
        logging.getLogger(__name__).warning(
            "write_work_log 跳过：user_id 为 None (action=%s, entity=%s)",
            action, entity_name,
        )
        return None

    log = WorkLog(
        category=log_type,
        content=" | ".join(parts),
        log_date=date.today(),
        **{k: v for k, v in kwargs.items() if k in _WORKLOG_COLS},
    )
    db.add(log)
    if commit:
        safe_commit(db)
    else:
        # 事务内调用：不中途提交，由调用方在事务边界统一 safe_commit
        db.flush()
    return log
