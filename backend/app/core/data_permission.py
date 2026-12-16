"""Data permission / scope utilities — SINGLE SOURCE OF TRUTH.

This module consolidates what used to be **four** parallel data-scoping
implementations (removed 2026-09):

* ``core/data_permission.py``        — role-based :class:`DataScope`
  (``get_data_scope`` / ``apply_scope_to_query`` / ``filter_by_data_scope``).
* ``core/unified_data_scope.py``     — org-tree :class:`OrgScopeFilter`
  (``_get_org_subtree`` / ``get_org_scope``).
* ``core/data_scope_adapter.py``     — Select/Query adapter
  (``apply_scope_filter`` / ``get_accessible_org_ids``).
* ``services/village/data_permission.py`` — thin forwarder.

All callers must import from **this** module.

Semantics:

* :func:`get_data_scope` maps roles to scopes: super-admin→ALL, admin→OWN_DEPT,
  others→OWN.
* :func:`filter_by_data_scope` / :func:`apply_scope_filter` (internal list/export
  paths, ~40 callers) follow the role semantics **strictly**: a department-level
  admin (``role="admin"``, ``is_superuser=False``) is limited to its own
  organization and its sub-tree — this preserves the military audit
  **S2 export-isolation red-line** (cross-org data must not leak).
* R27-H8 fix (2026-10-14): :func:`apply_scope_filter` used to grant *every*
  administrator unrestricted access, so the same department-level admin saw
  **all** rows on the funds / projects / villages lists while the export path
  (:func:`filter_by_data_scope`) showed only its own organization — one data
  plane, two answers.  The strict semantics is now the default; call sites that
  really need the org-tree visibility model (map / dashboard / statistics /
  organization tree — they also feed the org pickers) must opt in explicitly
  with ``admin_full_access=True``.
* W25 fix (2026-10-20): :func:`get_org_scope` used to keep the **org-tree
  visibility model** ("admin sees all"), which meant a department-level admin saw
  every organization through the 51 endpoints wired to it (households / media /
  consumption / school / map / bigscreen / pairing / donation …) while the
  ``apply_scope_filter`` plane showed only its own subtree — the very split R27-H8
  fixed on the other plane, left open here.  It now follows the **same strict
  role semantics** as :func:`apply_scope_filter`: only ``super_admin`` /
  ``is_superuser`` / explicit ``data_scope="all"`` bypass the filter; a
  department-level ``admin`` is limited to its own organization and its sub-tree.
  Regular users keep the org-tree scope their ``data_scope`` field declares
  (``org`` / ``org_children``) — that is a deliberate product choice for the
  business pages, not a privilege escalation.
"""

import logging
from enum import Enum
from typing import Any, List, Optional, Tuple, cast

from fastapi import Depends, HTTPException
from sqlalchemy import Select, false as sa_false, or_
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.constants import ROLE_ADMIN, ROLE_SUPER_ADMIN, normalize_role
from app.core.database import get_db
from app.core.permission_utils import is_admin, is_superuser
from app.core.security import get_current_user
from app.models.organization import Organization
from app.core.org_data_scope_shadow import observe_org_data_scope


def has_unrestricted_data_scope(user: Any) -> bool:
    """全仓唯一「可跨组织看全量」判定（T06）。

    规则：只有真正的超级管理员（``is_superuser`` 或 ``role=super_admin``）
    可以跨组织看全量。部门级 ``admin`` 即使被授予 ``data_scope="all"``，也只能
    在本组织及子树内；普通用户/只读角色的 ``all`` 一律降级为角色默认范围。

    历史实现曾在 ``apply_scope_filter`` / ``get_org_scope`` /
    ``get_accessible_org_ids`` 里各自判断 ``data_scope == "all"``，导致同一
    「部门管理员 + 全部数据」在列表/导出、组织树、组织对比三个入口分别得到
    全量、本组织、403。T06 起三处统一调用本函数，禁止再各自判断。
    """
    return is_superuser(user)


logger = logging.getLogger(__name__)

# Max depth when expanding the org tree (guards against cyclic parent refs).
_ORG_TREE_MAX_DEPTH = 10


# ════════════════════════════════════════════════════════════════════
#  PART 1 — Role-based DataScope
# ════════════════════════════════════════════════════════════════════

class DataScope(str, Enum):
    """Data visibility scopes."""

    ALL = "all"
    """See all records – super admin / administrator (see is_admin)."""

    OWN_DEPT = "own_dept"
    """See records belonging to the user's own department/organization."""

    OWN = "own"
    """See only the user's own records."""


def _get_user_org_id(user: Any) -> Any:
    """读取用户组织 ID（兼容历史 ``org_id`` 属性回退）。

    全仓唯一口径：get_data_scope 判定 OWN_DEPT 与本模块 get_accessible_org_ids
    展开组织树都经此函数，避免「两处各写一遍回退」再次漂移。
    """
    org_id = getattr(user, "organization_id", None)
    if org_id is None:
        org_id = getattr(user, "org_id", None)
    return org_id


def _query_session(query: Any) -> Optional[Session]:
    """从旧式 ORM ``Query`` 上取真实 Session（MagicMock / Select 一律视为无会话）。"""
    session = getattr(query, "session", None)
    return session if isinstance(session, Session) else None


def _record_session(record: Any) -> Optional[Session]:
    """从已持久化的 ORM 记录上取所属 Session；普通对象/未绑定实例返回 None。"""
    # 必须用实例 __dict__ 判定：MagicMock 对任意属性访问都会自动造值，
    # 直接 getattr(record, "_sa_instance_state") 在单测替身上恒为真。
    if "_sa_instance_state" not in getattr(record, "__dict__", {}):
        return None
    from sqlalchemy.orm import object_session

    return object_session(record)


def _resolve_subtree_org_ids(user: Any, db: Any) -> Optional[List[int]]:
    """按可用 Session 解析用户组织子树；无会话或解析失败返回 None。

    无会话（单测 SimpleNamespace / 跨库内存对象）时调用方回退「仅本组织」的
    等值过滤；有真实库时返回本组织及子树，与 :func:`apply_scope_filter` /
    :func:`get_org_scope` 保持同一口径（T06 补完）。
    """
    if db is None:
        return None
    try:
        org_ids = _get_scope_org_ids(user, db=db)
    except SQLAlchemyError:
        logger.debug("组织子树解析失败，回退仅按本组织过滤", exc_info=True)
        return None
    return org_ids or None


def get_data_scope(user: Any) -> DataScope:
    """Determine the data scope for a given user.

    Uses :func:`normalize_role` to map deprecated roles (``approval_leader``,
    ``manager``) to their current equivalents, ensuring consistent data
    scoping for legacy user accounts.

    R48：返回值完全不变；仅在 ``ORG_DATA_SCOPE_MODE=shadow`` 时额外做一次
    组织级 data_scope 的影子比较（只记日志，不参与过滤）。

    Args:
        user: A user model instance (must have ``role`` and optionally
            ``is_superuser`` attributes).

    Returns:
        The appropriate :class:`DataScope` value.
    """
    if user is None:
        return DataScope.OWN

    scope = _role_data_scope(user)
    observe_org_data_scope(user, scope.value)
    return scope


def _role_data_scope(user: Any) -> DataScope:
    """角色 → 数据范围（纯度 100%，供 get_data_scope 与影子层复用）。"""
    is_su = getattr(user, "is_superuser", False)
    role = normalize_role(getattr(user, "role", ""))

    if is_su or role == ROLE_SUPER_ADMIN:
        return DataScope.ALL

    if role == ROLE_ADMIN:
        # 部门级管理员必须有组织：无组织时降级为“仅本人”（ADR-0002 fail-closed）。
        # 历史缺陷：无组织 admin 仍返回 OWN_DEPT，而下游普遍写成
        #   scope == OWN_DEPT and current_user.organization_id
        # 条件为假即整体跳过过滤，导致无组织管理员可枚举全库用户
        # （/users 与 /users/staff-list 均已实测复现，2026-09-14 修复）。
        # 在此收口后，所有消费方（users / staff-list / rural_work / data_permission 内部）
        # 一并 fail-closed，无需各自补守卫。
        if _get_user_org_id(user) is None:
            return DataScope.OWN
        return DataScope.OWN_DEPT

    # user, viewer → 仅本人数据
    return DataScope.OWN


def apply_scope_to_query(
    query: Any,
    model: Any,
    user: Any,
    *,
    owner_field: str = "created_by",
    dept_field: str = "organization_id",
    db: Any = None,
) -> Any:
    """Add filters to a SQLAlchemy query based on the user's data scope.

    OWN_DEPT（部门级 admin）在能取得数据库会话时按「本组织及子树」过滤，
    与 :func:`apply_scope_filter` 口径一致；无会话（或不传 db 且 query 不是
    旧式 ORM Query）时回退为「仅本组织」等值过滤，保持历史调用兼容。

    Args:
        query: An existing SQLAlchemy :class:`Query` object.
        model: The ORM model class.
        user: The current user instance.
        owner_field: Name of the column holding the owner's user ID.
        dept_field: Name of the column holding the organization/department ID.
        db: Optional SQLAlchemy Session for org-subtree expansion.

    Returns:
        The filtered query.
    """
    scope = get_data_scope(user)

    if scope == DataScope.ALL:
        return query

    if scope == DataScope.OWN_DEPT:
        # 使用 dept_field 参数（调用者传入，通常为 organization_id）
        # 从 User 模型上读取同名属性（organization_id），兼容历史 org_id 回退。
        user_dept = getattr(user, dept_field, None)
        if user_dept is None and dept_field == "organization_id":
            user_dept = _get_user_org_id(user)
        if user_dept is not None and hasattr(model, dept_field):
            session = db if db is not None else _query_session(query)
            org_ids = _resolve_subtree_org_ids(user, session)
            if org_ids:
                return query.filter(getattr(model, dept_field).in_(org_ids))
            return query.filter(getattr(model, dept_field) == user_dept)
        # 部门/组织未设置，或模型缺组织列时回退到 OWN 范围（ADR-0002）
        logger.debug(
            "User has no organization or model lacks %s; falling back to OWN scope", dept_field
        )
        scope = DataScope.OWN  # 显式回退

    if scope == DataScope.OWN:
        owner_col = getattr(model, owner_field, None)
        if owner_col is None:
            # fail-closed（ADR-0002）：模型连 owner 字段都没有时无法安全限定，
            # 返回空集而非 AttributeError→500（如 legacy villages 表）
            logger.warning(
                "Model %s lacks owner field '%s'; data scope fail-closed to empty set",
                getattr(model, "__name__", model), owner_field,
            )
            return query.filter(sa_false())
        return query.filter(owner_col == getattr(user, "id", None))

    # 防御性兜底（ADR-0002 fail-closed，2026-10-29 审计）：
    # DataScope 未来扩展新枚举值、而此处尚未适配时，必须「什么都看不到」而不是
    # 「看到全部」。原实现 return query 等于放行全量 —— 与注释自称的「最严格语义」
    # 相反，也与本模块 check_record_access 对未知 scope 返回 False 的口径不一致
    # （同一数据面两条相反口径，最容易在扩展枚举值时静默泄漏全量）。
    # 由 TestUnknownScopeFallback 回归测试锁定。
    logger.warning("Unknown DataScope %r; data scope fail-closed to empty set", scope)
    return query.filter(sa_false())


def check_record_access(
    record: Any,
    user: Any,
    *,
    owner_field: str = "created_by",
    dept_field: str = "organization_id",
    db: Any = None,
) -> bool:
    """Check whether *user* is allowed to access a single *record*.

    OWN_DEPT 在可取得 Session 时允许用户本组织及子树内的记录，与列表口径
    :func:`apply_scope_filter` 一致；无会话时回退为「仅本组织」等值比较。

    Args:
        record: An ORM model instance.
        user: The current user.
        owner_field: Column name identifying the record owner.
        dept_field: Column name identifying the organization/department.
        db: Optional SQLAlchemy Session for org-subtree expansion.

    Returns:
        *True* if access is permitted.
    """
    scope = get_data_scope(user)
    if scope == DataScope.ALL:
        return True
    if scope == DataScope.OWN_DEPT:
        # fail-closed（ADR-0002 / R27-M40）：原实现直接比较 record.dept == user.dept，
        # 当两侧都为 None（用户无组织归属、或记录组织列为 NULL）时 None == None 为真
        # → **放行**，即无组织用户可访问全部「组织为 NULL」的记录。显式判空后拒绝，
        # 与 get_data_scope 对无组织 admin 的降级口径一致。
        record_org = getattr(record, dept_field, None)
        # 用户侧优先读同名字段（历史契约：调用方可传自定义 dept_field，如 org_id），
        # 缺省时回退到全仓统一的 _get_user_org_id（organization_id → org_id）。
        user_org = getattr(user, dept_field, None)
        if user_org is None:
            user_org = _get_user_org_id(user)
        if record_org is None or user_org is None:
            logger.warning(
                "check_record_access fail-closed: 组织归属缺失（record.%s=%r, user=%r）",
                dept_field, record_org, user_org,
            )
            return False
        if record_org == user_org:
            # 同组织快路径：部门级 admin 绝大多数详情访问命中此分支，
            # 避免每次读详情都展开组织子树（额外递归查询）。
            return True
        session = db if db is not None else _record_session(record)
        org_ids = _resolve_subtree_org_ids(user, session)
        if org_ids:
            return record_org in org_ids
        return False
    # OWN：仅记录创建者本人可见
    return getattr(record, owner_field, None) == getattr(user, "id", None)


def filter_by_data_scope(query, model, user, db=None, org_field="organization_id"):
    """按数据权限过滤查询（角色语义，与 :func:`get_data_scope` 一致）。

    * ``super_admin``（或 ``is_superuser``）→ ``DataScope.ALL``，不过滤；
    * ``admin`` → ``DataScope.OWN_DEPT``：**仅本组织**，跨组织记录被隔离；
    * 普通用户 → ``DataScope.OWN``：仅本人创建。

    ⚠️ 安全语义（军事审计红线 S2，见 ``test_import_export_permission_security``）：
    部门级管理员（``role="admin"`` 且 ``is_superuser=False``）导出资金/学校/项目时
    **必须**限定在本组织范围，**不得**跨组织泄漏。因此本函数**不做** admin 放行豁免
    ——它委托 :func:`apply_scope_to_query`，由 :func:`get_data_scope` 决定范围。

    注：本函数服务于内部列表/导出（async_export_service、data_quality 等约 40 处
    调用点），对部门级 admin 严格限定本组织及子树；面向组织树端点（map/dashboard 等）的
    :func:`apply_scope_filter` / :func:`get_org_scope` 同为该口径。
    """
    return apply_scope_to_query(
        query, model, user, owner_field="created_by", dept_field=org_field, db=db
    )


apply_data_scope = apply_scope_to_query


def require_data_permission(current_user, organization_id=None, created_by=None, db=None, error_message="无权执行此操作"):
    """检查数据权限。超级管理员自动通过；其他用户按数据范围判定。

    审计 P1（2026-11-08）：此前只做"同组织放行"，导致 ``data_scope="self"``
    的普通用户仍可读取/删除同组织他人记录（详情接口会解密 PII）。现按
    :func:`get_data_scope` 的角色语义分支，并显式尊重用户列的 ``self`` 配置：

    * ALL（超管/超管标识）→ 放行；
    * OWN_DEPT → 记录组织必须与用户组织一致（NULL 一律拒绝）；
    * OWN → 记录 ``created_by`` 必须是用户本人（NULL 一律拒绝，fail-closed）。
    """
    scope = get_data_scope(current_user)
    # 用户表上的 data_scope 是显式配置，语义上优先于角色默认值：
    # self/own → 仅本人；org/dept/own_dept → 同组织；all 只对管理员生效（不放大普通用户）。
    # 未显式配置时保持既有“有组织的用户可访问本组织记录”的契约（OWN_DEPT），
    # 只有显式 self 的账号才被收紧为仅本人（审计 P1 的真实修复目标）。
    explicit_scope = str(getattr(current_user, "data_scope", "") or "").strip().lower()
    if explicit_scope == "self":
        scope = DataScope.OWN
    elif explicit_scope in ("org", "org_children", "dept", "own_dept"):
        scope = DataScope.OWN_DEPT
    elif scope != DataScope.ALL and _get_user_org_id(current_user) is not None:
        scope = DataScope.OWN_DEPT
    if scope == DataScope.ALL:
        return True
    # 创建人本人始终可访问（与既有契约一致）；显式 self 用户也只有这一条通路。
    user_id = getattr(current_user, "id", None)
    if created_by is not None and user_id is not None and created_by == user_id:
        return True
    if scope == DataScope.OWN_DEPT:
        user_org = _get_user_org_id(current_user)
        if organization_id is not None and user_org is not None and organization_id == user_org:
            return True
    raise HTTPException(status_code=403, detail=error_message)


# ════════════════════════════════════════════════════════════════════
#  PART 2 — Org-tree based OrgScopeFilter
# ════════════════════════════════════════════════════════════════════

class OrgScopeFilter:
    """Org-based data scope filter.

    Used by map endpoints, dashboards, and any endpoint that filters
    by organization tree membership.
    """

    def __init__(
        self,
        is_admin: bool,
        org_ids: Optional[List[int]] = None,
        org_names: Optional[List[str]] = None,
        self_only: bool = False,
        user_id: Optional[int] = None,
    ):
        self.is_admin = is_admin
        self.org_ids = org_ids or []
        self.org_names = org_names or []
        self.self_only = self_only
        self.user_id = user_id

    def has_full_access(self) -> bool:
        """Return True if this scope grants access to all records."""
        return self.is_admin

    def filter_by_org_ids(self, query, *id_columns, created_by_column=None):
        """Apply precise org-ID–based filtering to *query*.

        Args:
            query: SQLAlchemy query object.
            *id_columns: One or more ``organization_id`` columns to filter on.
            created_by_column: Optional ``created_by`` column for ``self_only`` mode.

        Returns:
            The filtered query.
        """
        if self.is_admin:
            return query

        if self.self_only:
            if created_by_column is not None and self.user_id is not None:
                return query.filter(created_by_column == self.user_id)
            return query.filter(False)

        if not self.org_ids:
            return query.filter(False)

        conditions = [col.in_(self.org_ids) for col in id_columns]
        if conditions:
            return query.filter(or_(*conditions))
        return query.filter(False)


def _get_org_subtree(
    db: Session,
    org_id: int,
    _depth: int = 0,
    _visited: Optional[set] = None,
) -> Tuple[List[int], List[str]]:
    """Single-pass traversal: get IDs and names of *org_id* and all descendants.

    Returns:
        (ids, names) tuple.
    """
    if _depth > _ORG_TREE_MAX_DEPTH:
        logger.warning("Org tree recursion exceeded max depth %d, truncated at org_id=%d", _ORG_TREE_MAX_DEPTH, org_id)
        return [], []
    if _visited is None:
        _visited = set()
    if org_id in _visited:
        logger.warning("Org tree cycle detected, org_id=%d", org_id)
        return [], []
    _visited.add(org_id)

    org = db.query(Organization).filter(Organization.id == org_id).first()
    if not org:
        return [], []

    ids: List[int] = [cast(int, org.id)]
    names: List[str] = [cast(str, org.name)]
    for child in db.query(Organization).filter(Organization.parent_id == org_id).all():
        child_ids, child_names = _get_org_subtree(db, cast(int, child.id), _depth + 1, _visited)
        ids.extend(child_ids)
        names.extend(child_names)
    return ids, names


def assert_org_reachable(
    db: Session,
    current_user,
    org_id: int,
    *,
    action: str = "访问",
    subtree_resolver=None,
) -> None:
    """组织可达性守卫（跨组织越权的唯一实现）。

    超管放行；非超管只允许其自身组织子树内的组织。用于所有接受 org_id
    路径/载荷参数的「上级管理下级」端点，防止部门级 admin 传入其它组织的 id
    读写对方数据（跨组织越权）。

    Args:
        db: 数据库会话。
        current_user: 当前用户对象。
        org_id: 目标组织 ID。
        action: 越权时错误信息中的动作描述（如"管理模块策略"）。
        subtree_resolver: 组织子树解析函数（默认 _get_org_subtree）。
            保留该参数以便调用方沿用模块级的可 patch 引用。

    Raises:
        HTTPException: 403 —— 目标组织不在调用者可及范围内。
    """
    if is_superuser(current_user):
        return
    resolver = subtree_resolver or _get_org_subtree
    user_org_id = getattr(current_user, "organization_id", None)
    allowed_org_ids = resolver(db, user_org_id)[0] if user_org_id is not None else []
    scope = OrgScopeFilter(is_admin=False, org_ids=allowed_org_ids)
    reachable = scope.filter_by_org_ids(
        db.query(Organization).filter(Organization.id == org_id), Organization.id
    ).first()
    if reachable is None:
        raise HTTPException(status_code=403, detail=f"无权对该组织{action}")


async def get_org_scope(  # noqa: C901 - 数据范围四类角色/六种组合，拆分反而分散审计口径
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OrgScopeFilter:
    """FastAPI dependency — resolves the org-based data scope for *current_user*.

    Uses the user's ``role``, ``data_scope`` field and ``organization_id``
    to build an :class:`OrgScopeFilter`.

    口径（T06 统一，与 :func:`apply_scope_filter` 一致）：
        * 仅 ``super_admin`` / ``is_superuser`` → 全量，非超管的 ``data_scope="all"`` 不再全量；
        * 部门级 ``admin``（``is_superuser=False``）→ **本组织及子树**，绝不放行全量；
        * 其他角色 → 按其 ``data_scope`` 字段（``org`` / ``org_children`` / ``self``），
          非法的 ``all`` 降级为 ``self``。
    """
    role = getattr(current_user, "role", "user")
    user_data_scope = getattr(current_user, "data_scope", "org") or "org"

    # T06：只有真正的超级管理员可因 data_scope="all" 全量；部门级 admin 的 all
    # 收敛为本组织及子树，普通用户的 all 收敛为仅本人。此前这里无条件把 all
    # 当作全局管理员，与 apply_scope_filter 的严格口径冲突。
    if user_data_scope == "all":
        if has_unrestricted_data_scope(current_user):
            return OrgScopeFilter(is_admin=True)
        # 非超管的 all 继续走角色/self 分支；普通用户落到 self 分支。
        user_data_scope = "self"

    # 真正的全局管理员才放行全量。R27-H8/R28 只收口了 apply_scope_filter，
    # 本函数漏收口 → 部门级 admin 经 51 个调用点跨组织可见（W25 修复）。
    if is_superuser(current_user) or normalize_role(role) == ROLE_SUPER_ADMIN:
        return OrgScopeFilter(is_admin=True)

    org_id = getattr(current_user, "organization_id", None)

    def _no_org_self_only() -> OrgScopeFilter:
        """无组织归属 fail-closed（ADR-0002）：回退"仅本人"，绝不 is_admin 放行全量"""
        return OrgScopeFilter(
            is_admin=False,
            org_ids=[],
            org_names=[],
            self_only=True,
            user_id=getattr(current_user, "id", None),
        )

    # ── 部门级管理员：数据面严格口径（本组织及子树），忽略 data_scope 字段 ──
    # 军审红线 S2：部门级 admin 导出/列表不得跨组织；此处与 apply_scope_filter
    # 的 OWN_DEPT 分支保持同一语义，避免"列表看全量、导出只看本组织"的分裂。
    if normalize_role(role) == ROLE_ADMIN:
        if not org_id:
            # 无组织 admin → fail-closed 仅本人（与 get_data_scope:117-118 一致）
            return _no_org_self_only()
        if db is None:
            # 无会话时无法展开子树 → 至少限本组织（绝不放行全量）
            return OrgScopeFilter(is_admin=False, org_ids=[org_id], org_names=[])
        org_ids, org_names = _get_org_subtree(db, org_id)
        if not org_ids:
            # 组织已不存在/树为空 → fail-closed 至少限本组织
            return OrgScopeFilter(is_admin=False, org_ids=[org_id], org_names=[])
        return OrgScopeFilter(is_admin=False, org_ids=org_ids, org_names=org_names)

    # Self only
    if user_data_scope == "self":
        return OrgScopeFilter(
            is_admin=False,
            org_ids=[],
            org_names=[],
            self_only=True,
            user_id=getattr(current_user, "id", None),
        )

    # Single org
    if user_data_scope == "org":
        if not org_id:
            dept = getattr(current_user, "department", None)
            if dept:
                return OrgScopeFilter(is_admin=False, org_names=[dept], org_ids=[])
            return _no_org_self_only()
        org = db.query(Organization).filter(Organization.id == org_id).first()
        org_names = [cast(str, org.name)] if org else []
        return OrgScopeFilter(is_admin=False, org_names=org_names, org_ids=[org_id])

    # org_children (default): current org + all descendants
    if not org_id:
        dept = getattr(current_user, "department", None)
        if dept:
            return OrgScopeFilter(is_admin=False, org_names=[dept], org_ids=[])
        return _no_org_self_only()

    org_ids, org_names = _get_org_subtree(db, org_id)
    if not org_names:
        dept = getattr(current_user, "department", None)
        if dept:
            return OrgScopeFilter(is_admin=False, org_names=[dept], org_ids=org_ids)
        return _no_org_self_only()

    return OrgScopeFilter(is_admin=False, org_names=org_names, org_ids=org_ids)


# ════════════════════════════════════════════════════════════════════
#  PART 3 — Select/Query unified adapter
# ════════════════════════════════════════════════════════════════════

class DataScopeFilterError(RuntimeError):
    """模型缺少数据范围过滤字段且无法安全降级时抛出（fail-closed, ADR-0002）"""


def get_accessible_org_ids(user: Any, db: Any = None) -> Optional[List[int]]:
    """计算用户可访问的组织 ID 列表（统一权限计算入口）。

    返回值约定：
        * ``None``      -- 不限制（管理员 / 全局权限）
        * ``[]``        -- 无组织级访问权限（调用方应回退到"仅本人"过滤或返回空结果）
        * ``[id, ...]`` -- 可访问的组织 ID 列表

    Args:
        user: 当前用户对象（需有 role / is_superuser / organization_id 等属性）。
        db: 可选的 SQLAlchemy Session。提供时按组织树展开（包含下级组织）；
            不提供时仅返回用户本组织 ID。

    注意：
        当用户范围为"仅本人"(OWN / data_scope="self") 时，本函数返回 ``[]``，
        因为该范围无法用组织 ID 表达；:func:`apply_scope_filter` 会据此回退到
        ``created_by == user.id`` 的所有者过滤。
    """
    if user is None:
        return []

    # T06：只有真正的超级管理员返回 None（不受组织限制）。
    # 部门级 admin 即使 data_scope="all" 也只能返回本组织及子树 —— 以前这里
    # 用 is_admin(user) 提前 return None，任何直接调用方都会把部门级 admin
    # 当作全局管理员；与 apply_scope_filter 的严格口径相反。
    if has_unrestricted_data_scope(user):
        return None

    # 兼容 user.data_scope 字段（组织树体系的显式配置）
    user_data_scope = getattr(user, "data_scope", None)
    if user_data_scope == "self":
        return []

    scope = get_data_scope(user)
    if scope == DataScope.ALL:
        return None

    org_id = _get_user_org_id(user)

    if scope == DataScope.OWN_DEPT and org_id is not None:
        if db is not None:
            # 组织树展开：本组织 + 所有下级（与 OrgScopeFilter 语义一致）
            org_ids, _names = _get_org_subtree(db, org_id)
            return org_ids if org_ids else [org_id]
        return [org_id]

    # OWN 范围或无组织归属：无组织级权限
    return []


def _get_scope_org_ids(user: Any, db: Any = None) -> List[int]:
    """严格口径下的可访问组织 id：本组织 + 全部下级（R27-H8）。

    与 :func:`get_accessible_org_ids` 的差别：后者对管理员返回 ``None``
    （"不受组织限制"，服务于全局管理员语义），本函数**永不返回 None**，
    供内部数据面在"部门级 admin 也要收敛到本组织子树"时使用。
    无组织归属时返回空列表（调用方据此 fail-closed 降级为仅本人）。
    """
    org_id = _get_user_org_id(user)
    if org_id is None:
        return []
    if db is not None:
        org_ids, _names = _get_org_subtree(db, org_id)
        return org_ids if org_ids else [org_id]
    return [org_id]


def apply_scope_filter(
    query: Any,  # sqlalchemy.orm.Query 或 sqlalchemy.Select
    user: Any,
    model: Any,
    org_id_field: str = "organization_id",
    *,
    owner_field: str = "created_by",
    db: Any = None,
    admin_full_access: bool = False,
) -> Any:
    """统一数据权限过滤入口。

    自动检测 query 类型（SQLAlchemy 2.0 ``Select`` vs 旧式 ``Query``）
    并应用对应的过滤方式：``Select`` 用 ``.where()``，``Query`` 用 ``.filter()``。

    Args:
        query: SQLAlchemy ``Query`` 或 ``Select`` 对象。
        user: 当前用户对象。
        model: 目标 ORM 模型类（用于解析过滤字段）。
        org_id_field: 组织 ID 字段名（默认 ``organization_id``）。
        owner_field: 所有者字段名（默认 ``created_by``，用于"仅本人"范围）。
        db: 可选 Session。提供时按组织树展开可访问组织（含下级）。
        admin_full_access: **默认 False（严格口径）**。仅当调用点属于"组织树可见性
            模型"（地图 / 大屏 / 统计 / 组织树等，需要 admin 看到全量才能正常渲染
            组织下拉与全局大屏）时才显式传 True。内部数据面列表 / 详情 / 导出
            **必须**保持默认，否则部门级 admin 会看到跨组织全量（R27-H8）。

    Returns:
        过滤后的 query 对象（与入参同类型）。

    行为说明（默认严格口径）：
        * 部门级 admin（role=admin, is_superuser=False）-> ``IN (本组织及子树)``，
          与 :func:`filter_by_data_scope` / 导出链路口径一致（军审红线 S2）；
        * super_admin / is_superuser / data_scope="all" -> 不过滤（全局管理员）；
        * admin_full_access=True 时，admin 亦不过滤（组织树可见性模型）；
        * 部门范围(OWN_DEPT) -> ``model.org_id_field IN (可访问组织IDs)``；
          用户无组织归属时回退到"仅本人"；
        * 仅本人(OWN / data_scope="self") -> ``model.owner_field == user.id``；
        * 模型缺少组织字段 -> fail-closed（ADR-0002）：降级为"仅本人"并记
          error 日志，绝不静默放行全量；连 owner 字段也缺失则抛错拒绝。
    """
    # 全局管理员（super_admin / is_superuser）不受数据权限限制；
    # 部门级 admin 仅在调用点显式声明 admin_full_access=True 时放行（R27-H8）。
    if admin_full_access and is_admin(user):
        return query

    # T06：data_scope="all" 不再是跨组织豁免。只有真正的超级管理员可全量；
    # 部门级 admin 的 all 收敛为本组织及子树，普通用户的 all 收敛为角色默认
    # （仅本人）。此处不再提前 return query —— 交给下面的角色/范围分支统一判定。
    user_data_scope = getattr(user, "data_scope", None)
    if user_data_scope == "all" and has_unrestricted_data_scope(user):
        return query
    if user_data_scope == "self":
        return _apply_owner_filter(query, model, owner_field, user)

    scope = get_data_scope(user)
    if scope == DataScope.ALL:
        # ALL 只可能来自 super_admin / is_superuser（见 get_data_scope），
        # 属真正的全局管理员，不受 admin_full_access 开关约束。
        return query

    if scope == DataScope.OWN_DEPT:
        org_ids = get_accessible_org_ids(user, db=db)
        if org_ids is None:
            # None = "不受组织限制"（全局管理员 / data_scope="all"）。
            # 严格口径下（未显式声明 admin_full_access）不能据此放行全量：
            # 部门级 admin 收敛到"本组织及子树"，与导出链路同口径（R27-H8）。
            # super_admin / is_superuser 已在 scope == ALL 分支提前返回。
            if admin_full_access:
                return query
            org_ids = _get_scope_org_ids(user, db=db)
            if not org_ids:
                logger.warning(
                    "部门级管理员无组织归属，数据范围按 fail-closed 降级为仅本人",
                )
                return _apply_owner_filter(query, model, owner_field, user)
        if not org_ids:
            # 无组织归属 -> 回退到"仅本人"（与 apply_scope_to_query 行为一致）
            logger.debug("User has no organization; falling back to OWN scope")
            return _apply_owner_filter(query, model, owner_field, user)
        if _has_field(model, org_id_field):
            return _apply_org_filter(query, model, org_id_field, org_ids)
        # fail-closed（ADR-0002）：模型缺组织字段时禁止静默放行全量，
        # 降级为"仅本人"；连 owner 字段也缺失则抛错拒绝
        logger.error(
            "Model %s 缺少组织字段 '%s'，数据范围降级为仅本人(fail-closed)", model, org_id_field
        )
        return _apply_owner_filter(query, model, owner_field, user)

    # OWN 范围（或 OWN_DEPT 回退）
    return _apply_owner_filter(query, model, owner_field, user)


# ────────────────────────────────────────────────────────────────────
#  内部工具函数
# ────────────────────────────────────────────────────────────────────

def _is_select(query: Any) -> bool:
    """判断是否为 SQLAlchemy 2.0 Select 对象。"""
    return isinstance(query, Select)


def _has_field(model: Any, field: str) -> bool:
    return getattr(model, field, None) is not None


def _apply_org_filter(query: Any, model: Any, org_id_field: str, org_ids: List[int]) -> Any:
    """按组织 ID 列表过滤（IN 条件）。调用方须先用 _has_field 确认字段存在。"""
    org_field = getattr(model, org_id_field, None)
    if org_field is None:
        # 不可达：apply_scope_filter 已做 _has_field 前置检查（fail-closed 降级）
        raise DataScopeFilterError(f"Model {model.__name__} 缺少组织字段 '{org_id_field}'")
    if _is_select(query):
        return query.where(org_field.in_(org_ids))
    return query.filter(org_field.in_(org_ids))


def _apply_owner_filter(query: Any, model: Any, owner_field: str, user: Any) -> Any:
    """按所有者过滤（仅本人创建的数据）。

    模型缺少 owner 字段时 fail-closed 抛错（ADR-0002）——绝不允许静默放行全量。
    """
    owner_col = getattr(model, owner_field, None)
    if owner_col is None:
        raise DataScopeFilterError(
            f"Model {getattr(model, '__name__', model)} 缺少数据范围过滤字段 "
            f"'{owner_field}'，无法安全限定数据范围（fail-closed, ADR-0002）"
        )
    user_id = getattr(user, "id", None)
    if _is_select(query):
        return query.where(owner_col == user_id)
    return query.filter(owner_col == user_id)
