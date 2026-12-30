"""
审批工作流服务

完整的审批引擎实现，替代之前的空壳桩代码。
使用 ApprovalWorkflow/ApprovalNode/ApprovalTask/ApprovalRecord 数据模型。

Requirements: 3.1, 3.2, 3.4 - Multi-level approval workflow
"""

import logging
from datetime import datetime, time, timezone
from typing import Any, Dict, List, Optional, cast

from sqlalchemy import desc
from sqlalchemy.orm import Session, joinedload

from app.core.transaction import safe_commit
from app.utils.time_utils import to_utc_naive
from app.models.approval import (
    ApprovalAction,
    ApprovalNode,
    ApprovalRecord,
    ApprovalStatus,
    ApprovalTask,
    ApprovalWorkflow,
)

logger = logging.getLogger(__name__)


class ApprovalWorkflowService:
    """审批工作流服务 —— 管理审批流程、任务、记录的完整生命周期"""

    # 实体变更回写处理器注册表：{entity_type: callable(db, task)}
    # 业务模块（如 funds.py）在模块导入时注册，审批终态（通过/驳回）时回写业务实体状态，
    # 使「待审批任务板块」与「经费管理等业务板块」形成闭环。
    _ENTITY_APPLY_HANDLERS: Dict[str, Any] = {}

    def __init__(self, db: Session):
        self.db = db

    @classmethod
    def register_entity_apply_handler(cls, entity_type: str, handler) -> None:
        """注册实体变更回写处理器（幂等，重复注册覆盖）"""
        cls._ENTITY_APPLY_HANDLERS[entity_type] = handler

    # 审批终态回写失败标记（可查询、可重试，避免「任务成功但业务状态未变」永久不一致）
    APPLY_FAILED_SUFFIX = "_apply_failed"

    def apply_entity_change(self, task: "ApprovalTask") -> bool:
        """审批终态回写业务实体。

        Returns:
            True 回写成功（或无处理器）；False 失败 —— 调用方应将任务标记为
            ``{final_status}_apply_failed`` 以便查询与重试，而非静默吞掉。
        """
        handler = self._ENTITY_APPLY_HANDLERS.get(cast(str, task.entity_type))
        if not handler:
            return True
        try:
            # SAVEPOINT 隔离：直接 rollback() 会连带丢弃调用方已加入同一事务的
            # 审批记录（审批留痕消失）与刚赋值的 completed_at（深审 critical）。
            with self.db.begin_nested():
                handler(self.db, task)
            return True
        except Exception:  # pragma: no cover - 防御分支
            logger.error(
                "审批回写实体失败 entity_type=%s entity_id=%s",
                task.entity_type,
                task.entity_id,
                exc_info=True,
            )
            return False

    # ══════════════════════════════════════════════════════════════
    #  Workflow CRUD
    # ══════════════════════════════════════════════════════════════

    def create_workflow(
        self,
        name: str,
        entity_type: str,
        nodes: List[Dict],
        description: str = "",
        created_by: Optional[int] = None,
    ) -> ApprovalWorkflow:
        """创建审批流程

        Args:
            name: 流程名称
            entity_type: 实体类型
            nodes: [{"name": "", "approver_type": "user|role", "approver_id": 1, "timeout_hours": 24}, ...]
            description: 流程描述
            created_by: 创建人ID

        Raises:
            ValueError: 节点超过5级
        """
        if len(nodes) > 5:
            raise ValueError("最多支持5级审批")
        if len(nodes) == 0:
            raise ValueError("至少需要1个审批节点")

        workflow = ApprovalWorkflow(
            name=name,
            entity_type=entity_type,
            description=description,
            created_by=created_by,
            is_active=True,
        )
        self.db.add(workflow)
        self.db.flush()

        for i, node_data in enumerate(nodes, 1):
            node = ApprovalNode(
                workflow_id=workflow.id,
                level=i,
                name=node_data.get("name", f"第{i}级审批"),
                approver_type=node_data.get("approver_type", "user"),
                approver_id=node_data.get("approver_id"),
                timeout_hours=node_data.get("timeout_hours", 24),
            )
            self.db.add(node)

        safe_commit(self.db)
        self.db.refresh(workflow)
        return workflow

    def get_workflow(self, workflow_id: int) -> Optional[ApprovalWorkflow]:
        """获取审批流程"""
        return (
            self.db.query(ApprovalWorkflow)
            .options(joinedload(ApprovalWorkflow.nodes))
            .filter(ApprovalWorkflow.id == workflow_id)
            .first()
        )

    def list_workflows(
        self,
        entity_type: Optional[str] = None,
        is_active: Optional[bool] = None,
        skip: int = 0,
        limit: int = 100,
    ) -> List[ApprovalWorkflow]:
        """列出审批流程"""
        query = self.db.query(ApprovalWorkflow).options(joinedload(ApprovalWorkflow.nodes))
        if entity_type:
            query = query.filter(ApprovalWorkflow.entity_type == entity_type)
        if is_active is not None:
            query = query.filter(ApprovalWorkflow.is_active == is_active)
        return query.order_by(ApprovalWorkflow.id.desc()).offset(skip).limit(limit).all()

    def update_workflow(
        self,
        workflow_id: int,
        name: Optional[str] = None,
        description: Optional[str] = None,
        is_active: Optional[bool] = None,
    ) -> Optional[ApprovalWorkflow]:
        """更新审批流程（原子操作，所有变更在同一事务中提交）"""
        workflow = self.get_workflow(workflow_id)
        if not workflow:
            return None
        if name is not None:
            workflow.name = name
        if description is not None:
            workflow.description = description
        if is_active is not None:
            workflow.is_active = is_active
        safe_commit(self.db)
        self.db.refresh(workflow)
        return workflow

    def delete_workflow(self, workflow_id: int) -> bool:
        """删除审批流程（级联删除节点）"""
        workflow = self.get_workflow(workflow_id)
        if not workflow:
            return False
        self.db.delete(workflow)
        safe_commit(self.db)
        return True

    def ensure_default_workflow(self, entity_type: str, user_id: Optional[int] = None) -> ApprovalWorkflow:
        """确保默认审批流程存在（单机版自动创建单节点流程）"""
        existing = (
            self.db.query(ApprovalWorkflow)
            .filter(ApprovalWorkflow.entity_type == entity_type, ApprovalWorkflow.is_active == True)  # noqa: E712
            .first()
        )
        if existing:
            return existing

        return self.create_workflow(
            name=f"{entity_type}默认审批流程",
            entity_type=entity_type,
            # 默认节点不指定审批人：单机模式下任何登录用户均可审批（approve_task 放行未分配任务）
            nodes=[{"name": "直接审批", "approver_type": "user", "approver_id": None, "timeout_hours": 48}],
            description="系统自动创建的默认审批流程",
            created_by=user_id,
        )

    # ══════════════════════════════════════════════════════════════
    #  Task Operations
    # ══════════════════════════════════════════════════════════════

    def submit_approval(
        self,
        entity_type: str,
        entity_id: int,
        submitter_id: int,
        change_data: Optional[Dict] = None,
        original_data: Optional[Dict] = None,
        title: str = "",
    ) -> Optional[ApprovalTask]:
        """提交审批申请

        自动匹配实体类型的活跃工作流，创建审批任务。
        若无匹配工作流，返回None。

        ## 幂等（W27，W26「空壳测试」暴露的真实缺陷）
        同一实体**已有内容相同的待审批任务**时，直接返回该任务，不新建第二条 ——
        原实现无此判定，重复提交（双击保存、前端重试、真门禁下用户重复点提交）
        会在待审批板块堆出多条同实体任务，审批人需逐条处理才能让变更生效。
        「重复提交返回既存状态」本就是本功能的设计意图（见
        ``tests/test_approval_idempotency.py``），只是此前从未被断言过。

        **判定口径是「同一变更」而非「同一实体」**：`change_data` 不同说明是一次
        新的修改（如创建后再编辑），必须允许其独立进入审批流，不能被前一条任务吞掉。
        `isinstance` 守卫同时保证测试替身（MagicMock）不会被误判为已存在任务。
        """
        existing = (
            self.db.query(ApprovalTask)
            .filter(
                ApprovalTask.entity_type == entity_type,
                ApprovalTask.entity_id == entity_id,
                ApprovalTask.status == ApprovalStatus.PENDING.value,
            )
            .order_by(ApprovalTask.id.desc())
            .first()
        )
        if isinstance(existing, ApprovalTask) and (
            (existing.change_data or None) == (change_data or None)
        ):
            return existing

        workflow = (
            self.db.query(ApprovalWorkflow)
            .options(joinedload(ApprovalWorkflow.nodes))
            .filter(
                ApprovalWorkflow.entity_type == entity_type,
                ApprovalWorkflow.is_active == True,  # noqa: E712
            )
            .first()
        )

        if not workflow or not workflow.nodes:
            return None

        first_node = workflow.nodes[0]
        approver_id = first_node.approver_id
        # role 类型节点：approver_id 存的是角色标识，需解析为具体用户
        # （单机版：解析为管理员；无管理员时保持未分配，由待审批板块兜底可见）
        if getattr(first_node, "approver_type", "user") == "role":
            approver_id = self._resolve_role_approver_id(first_node.approver_id)

        task = ApprovalTask(
            workflow_id=workflow.id,
            entity_type=entity_type,
            entity_id=entity_id,
            submitter_id=submitter_id,
            current_level=1,
            current_approver_id=approver_id,
            status=ApprovalStatus.PENDING.value,
            change_data=change_data,
            original_data=original_data,
            title=title,
        )
        self.db.add(task)
        safe_commit(self.db)
        self.db.refresh(task)

        # ── 审批消息推送（审批人未分配时跳过，避免 user_id=None 违反外键约束）──
        if task.current_approver_id is None:
            logger.warning(
                "审批任务 %s 未分配审批人，跳过消息推送（entity=%s:%s）",
                task.id, entity_type, entity_id,
            )
            return task
        try:
            from app.models.message import Message
            msg = Message(
                user_id=task.current_approver_id,
                title=f"新的审批任务: {title or entity_type}",
                content=f"您有一个待审批的{entity_type}申请需要处理（任务ID: {task.id}）",
                message_type="approval",
                link="/approval/pending",
                is_read=False,
            )
            self.db.add(msg)
            safe_commit(self.db)
        except ImportError:  # pragma: no cover - 可选依赖未安装时的功能降级分支
            logger.warning("消息模块不可用，跳过审批推送")
        except Exception:
            self.db.rollback()
            logger.warning("审批消息推送失败（非致命）", exc_info=True)

        return task

    @staticmethod
    def _resolve_role_approver_id(role_identifier: Any) -> Optional[int]:
        """将 role 类型审批节点的角色标识解析为具体用户 ID（单机版：任意管理员）。

        解析失败返回 None（任务保持未分配，待审批板块仍可见，管理员可用单机版路径审批）。
        """
        try:
            from app.core.constants import normalize_role

            role = normalize_role(str(role_identifier or ""))
            from app.models.user import User as UserModel

            from app.core.space_registry import new_space_session

            session = new_space_session()
            try:
                if role in ("admin", "super_admin"):
                    user = (
                        session.query(UserModel)
                        .filter(UserModel.role.in_(("admin", "super_admin")))
                        .first()
                    )
                    return user.id if user else None
            finally:
                session.close()
        except Exception:
            logger.warning("解析角色审批人失败 role=%s", role_identifier, exc_info=True)
        return None

    def get_task(self, task_id: int) -> Optional[ApprovalTask]:
        """获取审批任务"""
        return (
            self.db.query(ApprovalTask)
            .options(joinedload(ApprovalTask.records), joinedload(ApprovalTask.workflow))
            .filter(ApprovalTask.id == task_id)
            .first()
        )

    def get_pending_tasks(
        self,
        approver_id: int,
        skip: int = 0,
        limit: int = 100,
        include_all: bool = False,
    ) -> List[ApprovalTask]:
        """获取待审批任务列表

        include_all=True（单机版管理员视角）：返回所有 pending 任务；
        否则返回「分配给当前用户 OR 当前用户提交」的 pending 任务，
        保证普通用户既能看到待自己审批的，也能看到自己提交待审的申请。
        """
        from sqlalchemy import or_

        query = (
            self.db.query(ApprovalTask)
            .options(joinedload(ApprovalTask.workflow), joinedload(ApprovalTask.submitter))
            .filter(ApprovalTask.status == ApprovalStatus.PENDING.value)
        )
        if not include_all:
            query = query.filter(
                or_(
                    ApprovalTask.current_approver_id == approver_id,
                    ApprovalTask.submitter_id == approver_id,
                )
            )
        return (
            query.order_by(desc(ApprovalTask.priority), desc(ApprovalTask.created_at))
            .offset(skip)
            .limit(limit)
            .all()
        )

    def count_pending_tasks(self, approver_id: int, include_all: bool = False) -> int:
        """统计待审批任务总数（与 get_pending_tasks 同口径，供分页使用）"""
        from sqlalchemy import or_

        query = self.db.query(ApprovalTask).filter(
            ApprovalTask.status == ApprovalStatus.PENDING.value
        )
        if not include_all:
            query = query.filter(
                or_(
                    ApprovalTask.current_approver_id == approver_id,
                    ApprovalTask.submitter_id == approver_id,
                )
            )
        return query.count()

    def get_tasks_with_count(
        self,
        entity_type: Optional[str] = None,
        status: Optional[str] = None,
        submitter_id: Optional[int] = None,
        completed: Optional[bool] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        skip: int = 0,
        limit: int = 100,
    ) -> Dict[str, Any]:
        """获取审批任务列表（含总数），供审批历史/我的申请页使用

        completed=True → 仅返回非 pending 任务（已办结）;
        completed=False → 仅返回 pending 任务。
        date_from/date_to: 提交时间范围过滤（ISO 日期，如 2026-08-01）。
        """
        query = self.db.query(ApprovalTask).options(
            joinedload(ApprovalTask.workflow),
            joinedload(ApprovalTask.submitter),
            joinedload(ApprovalTask.current_approver),
            joinedload(ApprovalTask.records),
        )
        if entity_type:
            query = query.filter(ApprovalTask.entity_type == entity_type)
        if status:
            query = query.filter(ApprovalTask.status == status)
        if completed is not None:
            if completed:
                query = query.filter(ApprovalTask.status != ApprovalStatus.PENDING.value)
            else:
                query = query.filter(ApprovalTask.status == ApprovalStatus.PENDING.value)
        if submitter_id is not None:
            query = query.filter(ApprovalTask.submitter_id == submitter_id)
        if date_from:
            try:
                start_local = datetime.fromisoformat(date_from)
                query = query.filter(
                    ApprovalTask.created_at >= to_utc_naive(start_local)
                )
            except ValueError:
                logger.warning("忽略非法 date_from: %s", date_from)
        if date_to:
            try:
                end_local = datetime.fromisoformat(date_to)
                if end_local.time() == time.min:
                    end_local = datetime.combine(end_local.date(), time.max)
                query = query.filter(
                    ApprovalTask.created_at <= to_utc_naive(end_local)
                )
            except ValueError:
                logger.warning("忽略非法 date_to: %s", date_to)

        total = query.count()
        items = (
            query.order_by(desc(ApprovalTask.created_at))
            .offset(skip)
            .limit(limit)
            .all()
        )
        return {"items": items, "total": total}

    def get_all_tasks_with_count(
        self,
        entity_type: Optional[str] = None,
        status: Optional[str] = None,
        submitter_id: Optional[int] = None,
        skip: int = 0,
        limit: int = 100,
    ) -> Dict[str, Any]:
        """获取任务列表及总数"""
        query = self.db.query(ApprovalTask).options(
            joinedload(ApprovalTask.workflow), joinedload(ApprovalTask.records)
        )
        if entity_type:
            query = query.filter(ApprovalTask.entity_type == entity_type)
        if status:
            query = query.filter(ApprovalTask.status == status)
        if submitter_id:
            query = query.filter(ApprovalTask.submitter_id == submitter_id)

        total = query.count()
        items = query.order_by(desc(ApprovalTask.created_at)).offset(skip).limit(limit).all()
        return {"items": items, "total": total}

    def approve_task(
        self,
        task_id: int,
        approver_id: int,
        opinion: str = "",
        standalone: bool = False,
    ) -> Optional[ApprovalTask]:
        """审批通过当前级别

        standalone=True: 单机模式，跳过审批人验证

        当前级别通过后：
        - 若还有下一级 → 推进到下一级
        - 若已是最后一级 → 标记为APPROVED
        """
        task = self.get_task(task_id)
        if not task or task.status != ApprovalStatus.PENDING.value:
            return None

        # 单机模式语义：``standalone=True``（管理员）跳过审批人校验。
        # W25 收口：``current_approver_id is None``（未分配审批人 —— role 型节点
        # 解析失败时即产生该状态，见 _resolve_role_approver_id）原先与「指派给本人」
        # 一起被放行，等价于**任何登录用户**都能通过任意未分配任务，并触发业务实体
        # 状态回写（经费 pending→approved 等于绕过审批链放款）。现改为 fail-closed：
        # 未分配任务仅管理员（standalone）可处理。
        if not standalone:
            if task.current_approver_id is None:
                return None
            if task.current_approver_id != approver_id:
                return None

        # 当前级别（审批记录按操作发生时的级别落库）
        record_level = cast(int, task.current_level)

        # 检查是否有下一级
        workflow: Any = task.workflow  # 关系属性静态类型为 Mapped[Any]，取节点前先落地
        workflow_nodes = sorted(workflow.nodes, key=lambda n: n.level)
        next_level = record_level + 1

        if next_level <= len(workflow_nodes):
            next_node = workflow_nodes[next_level - 1]
            next_approver = next_node.approver_id
            # role 类型节点：晋级时同样解析为具体用户（与提交流程一致）
            if getattr(next_node, "approver_type", "user") == "role":
                next_approver = self._resolve_role_approver_id(next_node.approver_id)
            claim_values: Dict[str, Any] = {
                "current_level": next_level,
                "current_approver_id": next_approver,
            }
        else:
            claim_values = {
                "status": ApprovalStatus.APPROVED.value,
                "completed_at": datetime.now(timezone.utc),
            }

        # M30（R27 排查）：原实现是 check-then-act —— 上面的 status/审批人校验与
        # 状态推进之间没有原子性，并发或重放请求会双双通过校验、各写一条审批
        # 记录并重复推进级别。改为带条件的原子 UPDATE 抢占：仅当行仍满足
        # status=pending 且 current_level 未被推进时才成功，rowcount != 1
        # 即视为已被他人处理，放弃本次操作。（SQLite 无行级 SELECT..FOR UPDATE，
        # 以 rowcount 校验作为稳定口径。）
        claimed = (
            self.db.query(ApprovalTask)
            .filter(
                ApprovalTask.id == task.id,
                ApprovalTask.status == ApprovalStatus.PENDING.value,
                ApprovalTask.current_level == record_level,
            )
            .update(cast(Any, claim_values), synchronize_session=False)
        )
        if claimed != 1:
            return None

        # 抢占成功：按库内新状态继续（apply_entity_change 读取 task.status）
        self.db.refresh(task)

        # 创建审批记录（抢占成功后才写，重放请求不会留下重复记录）
        record = ApprovalRecord(
            task_id=task.id,
            level=record_level,
            approver_id=approver_id,
            action=ApprovalAction.APPROVE.value,
            opinion=opinion,
        )
        self.db.add(record)

        if next_level > len(workflow_nodes):
            # 审批通过后执行数据变更（Requirement 3.6）：回写业务实体状态
            if not self.apply_entity_change(task):
                # 回写失败：任务不进入成功终态，标记为可查询/可重试的失败态
                task.status = ApprovalStatus.APPROVED.value + self.APPLY_FAILED_SUFFIX

        safe_commit(self.db)
        self.db.refresh(task)
        return task

    def reject_task(
        self,
        task_id: int,
        approver_id: int,
        opinion: str = "",
        standalone: bool = False,
    ) -> Optional[ApprovalTask]:
        """拒绝审批"""
        task = self.get_task(task_id)
        if not task or task.status != ApprovalStatus.PENDING.value:
            return None

        # W25 收口：未分配审批人的任务不再对任意登录用户放行（见 approve_task 同款说明）。
        if not standalone:
            if task.current_approver_id is None:
                return None
            if task.current_approver_id != approver_id:
                return None

        # M30：同 approve_task —— 原子抢占（status + current_level 双条件，
        # rowcount != 1 视为已被并发/重放请求处理）。
        record_level = cast(int, task.current_level)
        claimed = (
            self.db.query(ApprovalTask)
            .filter(
                ApprovalTask.id == task.id,
                ApprovalTask.status == ApprovalStatus.PENDING.value,
                ApprovalTask.current_level == record_level,
            )
            .update(
                {
                    "status": ApprovalStatus.REJECTED.value,
                    "completed_at": datetime.now(timezone.utc),
                },
                synchronize_session=False,
            )
        )
        if claimed != 1:
            return None
        self.db.refresh(task)

        record = ApprovalRecord(
            task_id=task.id,
            level=record_level,
            approver_id=approver_id,
            action=ApprovalAction.REJECT.value,
            opinion=opinion,
        )
        self.db.add(record)

        # 驳回回写业务实体状态（如经费：pending → rejected）
        if not self.apply_entity_change(task):
            task.status = ApprovalStatus.REJECTED.value + self.APPLY_FAILED_SUFFIX

        safe_commit(self.db)
        self.db.refresh(task)
        return task

    def retry_apply_entity_change(self, task_id: int) -> Optional["ApprovalTask"]:
        """重试审批终态的实体回写（针对 *_apply_failed 任务）。

        成功则将任务恢复为对应终态（approved/rejected），失败保持失败态返回任务。
        """
        task = self.get_task(task_id)
        if not task:
            return None
        if not str(task.status or "").endswith(self.APPLY_FAILED_SUFFIX):
            return None

        final_status = str(task.status)[: -len(self.APPLY_FAILED_SUFFIX)]
        if self.apply_entity_change(task):
            task.status = final_status
            logger.info(
                "审批回写重试成功 task=%s entity=%s:%s → %s",
                task.id, task.entity_type, task.entity_id, final_status,
            )
        else:
            logger.error(
                "审批回写重试仍失败 task=%s entity=%s:%s",
                task.id, task.entity_type, task.entity_id,
            )
        safe_commit(self.db)
        self.db.refresh(task)
        return task

    def withdraw_task(self, task_id: int, submitter_id: int) -> Optional[ApprovalTask]:
        """撤回审批申请（仅提交人可操作）"""
        task = self.get_task(task_id)
        if not task or task.status != ApprovalStatus.PENDING.value:
            return None
        if task.submitter_id != submitter_id:
            return None

        task.status = ApprovalStatus.WITHDRAWN.value
        task.completed_at = datetime.now(timezone.utc)
        safe_commit(self.db)
        self.db.refresh(task)
        return task

    def resubmit_approval(
        self,
        task_id: int,
        submitter_id: int,
        change_data: Optional[Dict] = None,
    ) -> Optional[ApprovalTask]:
        """重新提交被拒绝的审批"""
        task = self.get_task(task_id)
        if not task:
            return None
        if task.status not in (ApprovalStatus.REJECTED.value, ApprovalStatus.WITHDRAWN.value):
            return None
        if task.submitter_id != submitter_id:
            return None

        task.status = ApprovalStatus.PENDING.value
        task.current_level = 1
        task.completed_at = None
        if change_data is not None:
            task.change_data = change_data

        # 重置到第一级审批人
        workflow: Any = task.workflow  # 关系属性静态类型为 Mapped[Any]，取节点前先落地
        workflow_nodes = sorted(workflow.nodes, key=lambda n: n.level)
        if workflow_nodes:
            first_node = workflow_nodes[0]
            approver_id = first_node.approver_id
            # role 类型节点：重提交时同样需将角色标识解析为具体用户（与提交流程一致）
            if getattr(first_node, "approver_type", "user") == "role":
                approver_id = self._resolve_role_approver_id(first_node.approver_id)
            task.current_approver_id = approver_id

        # 记录「重新提交」动作，使审批意见读取不再显示旧的驳回原因
        record = ApprovalRecord(
            task_id=task.id,
            level=1,
            approver_id=submitter_id,
            action="resubmit",
            opinion=None,
        )
        self.db.add(record)

        # 任务回到 pending 后同步业务实体（R23 修复）：经费被驳回后重新提交时，
        # 只改任务不改经费会让「任务在审、经费仍显示已驳回」，且最终审批通过还会被
        # 回写处理器按"非 pending 不回写"静默忽略 —— 审批过了、经费永远停在已驳回。
        # 与 approve/reject 一致：回写失败必须落到可重试的 *_apply_failed 终态，
        # 不能吞掉返回值（否则任务显示在审、实体永远停在旧状态且无从发现）。
        if not self.apply_entity_change(task):
            task.status = ApprovalStatus.PENDING.value + self.APPLY_FAILED_SUFFIX
            logger.error(
                "重新提交回写实体失败 task=%s entity=%s:%s",
                task.id, task.entity_type, task.entity_id,
            )

        safe_commit(self.db)
        self.db.refresh(task)
        return task

    def submit_and_auto_approve(
        self,
        entity_type: str,
        entity_id: int,
        submitter_id: int,
        change_data: Optional[Dict] = None,
        original_data: Optional[Dict] = None,
    ) -> Optional[ApprovalTask]:
        """提交并自动通过所有级别（单机版快捷操作）

        如果entity_type没有活跃工作流，自动创建默认单节点工作流。
        """
        task = self.submit_approval(
            entity_type=entity_type,
            entity_id=entity_id,
            submitter_id=submitter_id,
            change_data=change_data,
            original_data=original_data,
        )
        if not task:
            # 自动创建默认工作流并重试
            self.ensure_default_workflow(entity_type, user_id=submitter_id)
            task = self.submit_approval(
                entity_type=entity_type,
                entity_id=entity_id,
                submitter_id=submitter_id,
                change_data=change_data,
                original_data=original_data,
            )
        if not task:
            return None

        workflow: Any = task.workflow  # 关系属性静态类型为 Mapped[Any]，取节点前先落地
        workflow_nodes = sorted(workflow.nodes, key=lambda n: n.level)
        for _node in workflow_nodes:
            task = self.approve_task(
                task_id=cast(int, task.id),
                approver_id=submitter_id,
                opinion="系统自动审批（单机模式）",
                standalone=True,
            )
            if task is None or task.status == ApprovalStatus.REJECTED.value:
                break

        return task

    def transfer_task(
        self,
        task_id: int,
        approver_id: int,
        transfer_to_id: int,
        reason: str = "",
        standalone: bool = False,
    ) -> Optional[ApprovalTask]:
        """转交审批任务给其他审批人

        standalone=True（管理员）或任务未分配审批人时跳过审批人校验。
        """
        task = self.get_task(task_id)
        if not task or task.status != ApprovalStatus.PENDING.value:
            return None
        if not standalone and task.current_approver_id not in (None, approver_id):
            return None

        record = ApprovalRecord(
            task_id=task.id,
            level=task.current_level,
            approver_id=approver_id,
            action=ApprovalAction.TRANSFER.value,
            opinion=f"转交给用户{transfer_to_id}",
            transfer_to_id=transfer_to_id,
            transfer_reason=reason,
        )
        self.db.add(record)

        task.current_approver_id = transfer_to_id
        safe_commit(self.db)
        self.db.refresh(task)
        return task

    def batch_approve(
        self,
        task_ids: List[int],
        approver_id: int,
        opinion: str = "批量同意",
        *,
        standalone: bool = False,
    ) -> Dict[str, Any]:
        """批量审批。

        standalone 默认 False（逐任务校验审批人归属）；只有调用方已确认
        （如 API 层已判定管理员）才可传 True 跳过校验 —— 历史上硬编码
        standalone=True 会让任何直接调用方绕过审批人校验。
        """
        success = []
        failed = []
        for tid in task_ids:
            try:
                result = self.approve_task(tid, approver_id, opinion, standalone=standalone)
                if result:
                    success.append(tid)
                else:
                    failed.append({"id": tid, "reason": "任务状态不允许审批"})
            except Exception as e:
                logger.warning("批量审批失败 task_id=%s: %s", tid, e, exc_info=True)
                # R2：异常原文不出站（failed[].reason 随响应返回前端），泛化文案 + 服务端日志留痕
                failed.append({"id": tid, "reason": "审批执行失败，请稍后重试或联系管理员"})
        return {"success": success, "failed": failed}

    def auto_approve_all_pending(self, approver_id: int) -> Dict[str, Any]:
        """自动通过所有待审批任务（单机版操作）

        每个任务独立事务：单个失败不影响其余任务（避免一次 commit 失败 500 全流程）。
        """
        pending = (
            self.db.query(ApprovalTask)
            .filter(ApprovalTask.status == ApprovalStatus.PENDING.value)
            .all()
        )
        approved = 0
        failed = 0
        for task in pending:
            try:
                result = self.approve_task(cast(int, task.id), approver_id, "自动批量审批", standalone=True)
                if result and result.status == ApprovalStatus.APPROVED.value:
                    approved += 1
                else:
                    failed += 1
            except Exception as e:
                failed += 1
                try:
                    self.db.rollback()
                except Exception as exc:  # pragma: no cover - 防御分支  # noqa: BLE001 - 兜底但必须留痕
                    logger.warning('auto_approve_all_pending 兜底失败（已降级）: %s', exc, exc_info=True)
                    pass
                logger.warning("自动批量审批失败 task_id=%s: %s", task.id, e)
        return {"total_pending": len(pending), "approved": approved, "failed": failed}

    # ══════════════════════════════════════════════════════════════
    #  History & Diff
    # ══════════════════════════════════════════════════════════════

    def get_approval_history(
        self,
        entity_type: Optional[str] = None,
        entity_id: Optional[int] = None,
        submitter_id: Optional[int] = None,
        status: Optional[str] = None,
        skip: int = 0,
        limit: int = 100,
    ) -> List[ApprovalRecord]:
        """获取审批历史记录（过滤在DB层执行，保证分页正确）"""
        query = self.db.query(ApprovalRecord).options(
            joinedload(ApprovalRecord.task), joinedload(ApprovalRecord.approver)
        )
        # JOIN ApprovalTask for entity/submitter/status filtering
        need_join = bool(entity_type and entity_id is not None) or submitter_id or status
        if need_join:
            query = query.join(ApprovalTask)
        if entity_type and entity_id is not None:
            query = query.filter(
                ApprovalTask.entity_type == entity_type,
                ApprovalTask.entity_id == entity_id,
            )
        if submitter_id:
            query = query.filter(ApprovalTask.submitter_id == submitter_id)
        if status:
            query = query.filter(ApprovalTask.status == status)
        return query.order_by(desc(ApprovalRecord.created_at)).offset(skip).limit(limit).all()

    def get_task_diff(self, task_id: int) -> Optional[Dict[str, Any]]:
        """获取任务的变更对比

        返回两种键名以兼容新旧调用方：
        - change_data / original_data / diff_fields（前端 PendingList/History 使用）
        - changed / original（旧调用方与历史测试使用）
        """
        task = self.get_task(task_id)
        if not task:
            return None

        change_data = task.change_data or {}
        original_data = task.original_data or {}
        if not isinstance(change_data, dict):
            change_data = {}
        if not isinstance(original_data, dict):
            original_data = {}

        # 计算实际变化的字段（原值与新值不相等）
        diff_fields = sorted(
            {
                key
                for key in set(original_data) | set(change_data)
                if original_data.get(key) != change_data.get(key)
            }
        )
        return {
            "changed": change_data,
            "original": original_data,
            "change_data": change_data,
            "original_data": original_data,
            "diff_fields": diff_fields,
            "task_id": task.id,
            "entity_type": task.entity_type,
            "entity_id": task.entity_id,
        }


def submit_entity_change_approval(
    db: Session,
    *,
    entity_type: str,
    entity_id: int,
    submitter_id: Optional[int],
    title: str = "",
    change_data: Optional[Dict] = None,
    original_data: Optional[Dict] = None,
    priority: int = 0,
) -> Optional[int]:
    """业务模块通用入口：数据变更自动创建审批任务（Requirement 3.2）。

    各业务板块（项目/学校/帮扶村/乡村工作/政策等）在数据变更落库后调用本函数，
    使变更进入「待审批任务板块」。无活跃工作流时自动创建默认单节点流程（单机版）。

    失败仅记录日志，不阻断业务操作。返回审批任务 ID（未创建时返回 None）。
    """
    try:
        # submitter_id 在公开签名上是 Optional（历史调用方可能没有登录主体），
        # 服务内部要求 int；cast 不改变运行期取值，None 仍按原路径由 except 兜底。
        effective_submitter_id = cast(int, submitter_id)
        service = ApprovalWorkflowService(db)
        task = service.submit_approval(
            entity_type=entity_type,
            entity_id=entity_id,
            submitter_id=effective_submitter_id,
            change_data=change_data,
            original_data=original_data,
            title=title,
        )
        if not task:
            service.ensure_default_workflow(entity_type, user_id=submitter_id)
            task = service.submit_approval(
                entity_type=entity_type,
                entity_id=entity_id,
                submitter_id=effective_submitter_id,
                change_data=change_data,
                original_data=original_data,
                title=title,
            )
        if task and priority:
            task.priority = priority
            safe_commit(db)
        return task.id if task else None
    except Exception:
        logger.warning(
            "创建审批任务失败 entity_type=%s entity_id=%s",
            entity_type,
            entity_id,
            exc_info=True,
        )
        return None


def history_item(record: Any) -> Dict[str, Any]:
    """审批历史一行（GET /approval/history 的行序列化）。

    legacy Column 下关系属性被静态检查看成 Mapped[Any]，这里集中取值，
    避免路由层到处写 `record.approver.username if record.approver else None`。
    """
    approver: Any = record.approver
    task: Any = record.task
    return {
        "id": record.id,
        "task_id": record.task_id,
        "action": record.action,
        "opinion": record.opinion,
        "level": record.level,
        "approver": approver.username if approver else None,
        "title": task.title if task else None,
        "entity_type": task.entity_type if task else None,
        "entity_id": task.entity_id if task else None,
        "status": task.status if task else None,
        "created_at": record.created_at.isoformat() if record.created_at else None,
    }
