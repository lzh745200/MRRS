"""组织编码补齐服务（迁移与只读预检共用）。

规则（v1.19.12 修订）：
1. 只处理 ``code IS NULL OR TRIM(code) = ''`` 的组织；任何已有非空 code
   （包括历史非法值）永不 UPDATE，只在报告里列为 blocking/manual-confirm。
2. 只采用明确证据：``account_package_exports`` 中无回执的在途账号包，其
   ``target_org_code`` 经 ``OrganizationCodeService.validate_admin_code``
   校验为权威六位行政区划代码，且其组织名精确对应唯一一个同名空码组织。
3. 多候选、同名歧义、目标码冲突、无在途包证据等情况一律保留空码并报告，
   不猜测、不生成随机 ``ORG-`` / 占位编码。
4. 所有 UPDATE 都带 ``code IS NULL OR TRIM(code) = ''`` 条件，非空 code
   永不被覆盖，重复执行无变化。

本模块只提供普通函数，迁移调用 :func:`run_org_code_backfill`，预检脚本调用
:func:`scan_org_code_backfill`。扫描路径只读，不修改数据。
"""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Optional, Sequence

from sqlalchemy import inspect as sa_inspect
from sqlalchemy import text
from sqlalchemy.engine import Connection

from app.services.organization_code_service import OrganizationCodeService

logger = logging.getLogger(__name__)

ORGANIZATIONS_TABLE = "organizations"
ACCOUNT_PACKAGE_EXPORTS_TABLE = "account_package_exports"
ACCOUNT_PACKAGE_RECEIPTS_TABLE = "account_package_receipts"

# 数据库层的最后一道闸门：只有空 code 行才允许被 UPDATE。
UPDATE_EMPTY_ORGANIZATION_CODE_SQL = (
    "UPDATE organizations SET code = :code "
    "WHERE id = :organization_id "
    "AND (code IS NULL OR TRIM(code) = '')"
)

IRREVERSIBLE_NOTE = (
    "组织编码回填为一次性数据修复：仅凭未回执账号包的明确目标码回填"
    "同名且唯一的空码组织，绝不修改已有非空编码，也不生成随机/占位编码；"
    "downgrade 为 no-op，不回退已回填编码。"
)

EXISTING_CODE_BLOCK_REASONS = ("invalid_existing_code", "noncanonical_existing_code")

_CONFLICT_DETAILS = {
    "missing_target_code": "在途账号包未提供 target_org_code，保留空码，需人工确认",
    "invalid_target_code": "target_org_code 不是有效的权威六位行政区划代码，保留空码，需人工确认",
    "missing_target_name": "在途账号包无法提供唯一的组织名，保留相关候选空码，需人工确认",
    "conflicting_target_names": "多个在途账号包对同一目标码声明了不同组织名，保留相关候选空码，需人工确认",
    "target_code_already_used": "目标码已被非空编码组织占用且不能确认同名归属，绝不覆盖，需人工确认",
    "no_matching_empty_organization": "目标码没有同名空码组织可回填，保留现有状态，需人工确认",
    "multiple_empty_organization_candidates": "同一目标码对应多个同名空码组织，多候选不猜，全部保留空码，需人工确认",
    "organization_claimed_by_multiple_target_codes": "同一空码组织被多个不同的目标区划码认领，全部保留空码，需人工确认",
    "conditional_update_skipped": "执行时组织编码已被其他操作写入或组织已不存在，未覆盖，需人工确认",
}

_BLOCKING_DETAILS = {
    **_CONFLICT_DETAILS,
    "invalid_existing_code": "现有非空编码不是有效的权威六位行政区划代码，迁移绝不修改，需人工确认",
    "noncanonical_existing_code": "现有非空编码不是规范编码（含多余空白或旧别名），迁移绝不修改，需人工确认",
    "no_pending_package_evidence": "空码组织没有可唯一确认的在途账号包证据，保留空码，需人工确认",
}


def _as_text(value: Any) -> str:
    """将数据库文本安全转为去首尾空白的字符串。"""
    if value is None:
        return ""
    return str(value).strip()


def _json_value(value: Any) -> Any:
    """把 datetime 等值转换为可 JSON 序列化的值。"""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    isoformat = getattr(value, "isoformat", None)
    if callable(isoformat):
        return isoformat()
    return str(value)


def is_empty_code(code: Any) -> bool:
    """空码判定与 SQL ``code IS NULL OR TRIM(code) = ''`` 同口径（TRIM 只去空格）。"""
    return code is None or (isinstance(code, str) and code.strip(" ") == "")


@dataclass(frozen=True)
class OrganizationRow:
    """用于规划组织编码补齐的最小组织快照。"""

    id: int
    name: str
    code: Optional[str]

    @property
    def is_empty_code(self) -> bool:
        return is_empty_code(self.code)

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "code": self.code}


@dataclass(frozen=True)
class PendingAccountPackage:
    """在途账号包（已导出但无回执）的账号编码线索。"""

    package_id: str
    target_org_code: Optional[str]
    organization_name: Optional[str]
    name_candidates: tuple[str, ...]
    name_problem: Optional[str]
    state: Optional[str] = None
    issued_at: Any = None
    expires_at: Any = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "package_id": self.package_id,
            "target_org_code": self.target_org_code,
            "organization_name": self.organization_name,
            "name_candidates": list(self.name_candidates),
            "name_problem": self.name_problem,
            "state": self.state,
            "issued_at": _json_value(self.issued_at),
            "expires_at": _json_value(self.expires_at),
        }


@dataclass(frozen=True)
class BackfillAssignment:
    """一个可安全执行的组织编码回填计划/结果。"""

    organization_id: int
    organization_name: str
    code: str
    package_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "organization_id": self.organization_id,
            "organization_name": self.organization_name,
            "code": self.code,
            "package_ids": list(self.package_ids),
            "source": "pending_account_package",
        }


@dataclass(frozen=True)
class BackfillConflict:
    """冲突或拒绝原因；冲突一律不填空码。"""

    reason: str
    target_org_code: Optional[str]
    organization_name: Optional[str]
    organization_ids: tuple[int, ...]
    package_ids: tuple[str, ...]
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "reason": self.reason,
            "target_org_code": self.target_org_code,
            "organization_name": self.organization_name,
            "organization_ids": list(self.organization_ids),
            "package_ids": list(self.package_ids),
            "detail": self.detail,
        }


@dataclass(frozen=True)
class BlockingManualConfirm:
    """保留原值、需要人工确认的组织（不自动补齐）。"""

    organization_id: int
    organization_name: str
    current_code: Optional[str]
    reason: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "organization_id": self.organization_id,
            "organization_name": self.organization_name,
            "current_code": self.current_code,
            "reason": self.reason,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class BackfillPlan:
    """一次规划的快照与目标：执行前不改任何数据。"""

    organizations: tuple[OrganizationRow, ...]
    pending_packages: tuple[PendingAccountPackage, ...]
    assignments: tuple[BackfillAssignment, ...]
    conflicts: tuple[BackfillConflict, ...]
    blocking: tuple[BlockingManualConfirm, ...]
    already_satisfied_package_ids: tuple[str, ...]

    @property
    def empty_organizations(self) -> tuple[OrganizationRow, ...]:
        return tuple(org for org in self.organizations if org.is_empty_code)


def extract_organization_names(meta: Any) -> tuple[str, ...]:
    """从账号包 ``meta`` 中提取组织名候选（去空白、去重，保持出现顺序）。"""
    data = meta
    if isinstance(meta, str):
        if not meta.strip():
            return ()
        try:
            data = json.loads(meta)
        except (TypeError, ValueError):
            return ()
    if not isinstance(data, Mapping):
        return ()
    for key in ("organization_names", "organization_name", "org_name", "unit_name", "organization"):
        if key not in data:
            continue
        value = data.get(key)
        raw_values = value if isinstance(value, (list, tuple)) else [value]
        names: list[str] = []
        for item in raw_values:
            if not isinstance(item, str):
                continue
            name = item.strip()
            if name and name not in names:
                names.append(name)
        if names:
            return tuple(names)
    return ()


def _table_names(connection: Connection) -> set[str]:
    try:
        return set(sa_inspect(connection).get_table_names())
    except Exception:  # noqa: BLE001 - 只读扫描尽量宽容  # nosec:swallow - 表探测失败按无表处理，迁移据此跳过
        return set()


def has_organizations_table(connection: Connection) -> bool:
    """迁移在历史/合成旧库上先探测表是否存在，缺失时只跳过、绝不建表或猜码。"""
    return ORGANIZATIONS_TABLE in _table_names(connection)


def load_organizations(
    connection: Connection, table_names: Optional[set[str]] = None
) -> tuple[OrganizationRow, ...]:
    """读取全部组织的 id/name/code（含停用组织，不做名称或状态过滤）。"""
    names = set(table_names) if table_names is not None else _table_names(connection)
    if ORGANIZATIONS_TABLE not in names:
        raise RuntimeError("组织编码补齐需要 organizations 表，请先升级到包含组织表的版本")
    rows = connection.execute(
        text("SELECT id, name, code FROM organizations ORDER BY id")
    ).mappings().all()
    return tuple(
        OrganizationRow(id=int(row["id"]), name=_as_text(row.get("name")), code=row.get("code"))
        for row in rows
    )


def _load_package_ids(connection: Connection, table_name: str, names: set[str]) -> tuple[str, ...]:
    if table_name not in names:
        return ()
    rows = (
        connection.execute(text(f"SELECT package_id FROM {table_name}"))  # nosec B608 - 表名来自本模块常量且已过白名单
        .scalars()
        .all()
    )
    return tuple(sorted({_as_text(row) for row in rows if _as_text(row)}))


def load_exported_package_ids(
    connection: Connection, table_names: Optional[set[str]] = None
) -> tuple[str, ...]:
    names = set(table_names) if table_names is not None else _table_names(connection)
    return _load_package_ids(connection, ACCOUNT_PACKAGE_EXPORTS_TABLE, names)


def load_receipt_package_ids(
    connection: Connection, table_names: Optional[set[str]] = None
) -> tuple[str, ...]:
    names = set(table_names) if table_names is not None else _table_names(connection)
    return _load_package_ids(connection, ACCOUNT_PACKAGE_RECEIPTS_TABLE, names)


def _build_pending_package(row: Mapping[str, Any]) -> PendingAccountPackage:
    candidates = extract_organization_names(row.get("meta"))
    name_problem: Optional[str] = None
    organization_name: Optional[str] = None
    if not candidates:
        name_problem = "missing_target_name"
    elif len(candidates) > 1:
        name_problem = "conflicting_target_names"
    else:
        organization_name = candidates[0]
    state = _as_text(row.get("state")) or None
    return PendingAccountPackage(
        package_id=_as_text(row.get("package_id")),
        target_org_code=_as_text(row.get("target_org_code")) or None,
        organization_name=organization_name,
        name_candidates=candidates,
        name_problem=name_problem,
        state=state,
        issued_at=row.get("issued_at"),
        expires_at=row.get("expires_at"),
    )


def load_pending_account_packages(
    connection: Connection, table_names: Optional[set[str]] = None
) -> tuple[PendingAccountPackage, ...]:
    """读取尚无回执的在途账号包；只读 SELECT，不依赖 ORM 会话。"""
    names = set(table_names) if table_names is not None else _table_names(connection)
    if ACCOUNT_PACKAGE_EXPORTS_TABLE not in names:
        return ()
    select_fields = (
        "e.id, e.package_id, e.target_org_code, e.meta, e.state, e.issued_at, e.expires_at"
    )
    sql = f"SELECT {select_fields} FROM {ACCOUNT_PACKAGE_EXPORTS_TABLE} AS e"  # nosec B608 - 表名来自本模块常量且已过白名单
    if ACCOUNT_PACKAGE_RECEIPTS_TABLE in names:
        sql += (
            " WHERE NOT EXISTS (SELECT 1 FROM "  # nosec B608 - 表名来自本模块常量且已过白名单
            f"{ACCOUNT_PACKAGE_RECEIPTS_TABLE} AS r WHERE r.package_id = e.package_id)"
        )
    sql += " ORDER BY e.id"
    rows = connection.execute(text(sql)).mappings().all()
    return tuple(_build_pending_package(dict(row)) for row in rows)


def _classify_existing_code(code: str) -> tuple[Optional[str], Optional[str]]:
    """返回 (规范化权威码或 None, 需要人工确认的问题类别或 None)。"""
    try:
        normalized = OrganizationCodeService.validate_admin_code(code.strip())
    except (TypeError, ValueError):
        return None, "invalid_existing_code"
    if normalized != code:
        return normalized, "noncanonical_existing_code"
    return normalized, None


def _owners_index(
    organizations: Sequence[OrganizationRow],
) -> tuple[dict[str, dict[int, OrganizationRow]], list[BlockingManualConfirm]]:
    """建立 非空码/规范化码 → 占用组织 列表，并记录非空码历史问题（不改值）。"""
    owners_by_code: dict[str, dict[int, OrganizationRow]] = defaultdict(dict)
    blocking: list[BlockingManualConfirm] = []
    for org in organizations:
        if org.is_empty_code:
            continue
        raw_code = "" if org.code is None else str(org.code)
        owner_keys = {raw_code.strip()}
        normalized, problem = _classify_existing_code(raw_code)
        if normalized:
            owner_keys.add(normalized)
        for key in owner_keys:
            if key:
                owners_by_code[key][org.id] = org
        if problem:
            blocking.append(
                BlockingManualConfirm(
                    organization_id=org.id,
                    organization_name=org.name,
                    current_code=org.code,
                    reason=problem,
                    detail=_BLOCKING_DETAILS[problem],
                )
            )
    return owners_by_code, blocking


def _conflict_sort_key(item: BackfillConflict) -> tuple[Any, ...]:
    return (item.target_org_code or "", item.reason, item.organization_ids, item.package_ids)


def _conflict(
    reason: str,
    target_org_code: Optional[str],
    organization_name: Optional[str],
    organization_ids: Sequence[int],
    package_ids: Sequence[str],
    detail: Optional[str] = None,
) -> BackfillConflict:
    return BackfillConflict(
        reason=reason,
        target_org_code=target_org_code,
        organization_name=organization_name,
        organization_ids=tuple(organization_ids),
        package_ids=tuple(package_ids),
        detail=detail or _CONFLICT_DETAILS[reason],
    )


def _mark_blocked(
    blocked_reasons: dict[int, str], organizations: Sequence[OrganizationRow], reason: str
) -> None:
    for org in organizations:
        blocked_reasons.setdefault(org.id, reason)


def _blocked_name_matches(
    empty_by_name: Mapping[str, Sequence[OrganizationRow]],
    names: Sequence[str],
    reason: str,
    blocked_reasons: dict[int, str],
) -> tuple[OrganizationRow, ...]:
    matched: list[OrganizationRow] = []
    for name in names:
        for org in empty_by_name.get(name, ()):
            matched.append(org)
    _mark_blocked(blocked_reasons, matched, reason)
    return tuple(matched)


def _package_group_evidence(
    code: str,
    packages: Sequence[PendingAccountPackage],
    empty_by_name: Mapping[str, Sequence[OrganizationRow]],
    blocked_reasons: dict[int, str],
) -> tuple[Optional[str], Optional[BackfillConflict]]:
    """校验同目标码在途包的组织名证据；无单一一致组织名时给出冲突。"""
    declared: list[str] = []
    conflicting = False
    for package in packages:
        if package.name_problem == "conflicting_target_names":
            conflicting = True
        for name in package.name_candidates:
            if name not in declared:
                declared.append(name)
    if not conflicting and not any(p.name_problem for p in packages) and len(declared) == 1:
        return declared[0], None

    reason = "conflicting_target_names" if conflicting or len(declared) > 1 else "missing_target_name"
    candidates = _blocked_name_matches(empty_by_name, declared, reason, blocked_reasons)
    detail = _CONFLICT_DETAILS[reason]
    if declared:
        detail += f"；声明组织名: {', '.join(declared)}"
    return None, _conflict(
        reason,
        code,
        declared[0] if len(declared) == 1 else None,
        [org.id for org in candidates],
        [p.package_id for p in packages],
        detail,
    )


def _resolve_package_group(
    code: str,
    packages: Sequence[PendingAccountPackage],
    empty_by_name: Mapping[str, Sequence[OrganizationRow]],
    owners_by_code: Mapping[str, Mapping[int, OrganizationRow]],
    blocked_reasons: dict[int, str],
) -> tuple[Optional[BackfillAssignment], list[BackfillConflict], list[str]]:
    """解析一个规范化目标码对应的在途账号包组：只接受唯一同名证据。"""
    target_name, conflict = _package_group_evidence(code, packages, empty_by_name, blocked_reasons)
    package_ids = [p.package_id for p in packages]
    if conflict is not None or target_name is None:
        return None, [conflict] if conflict is not None else [], []

    owners = sorted(owners_by_code.get(code, {}).values(), key=lambda org: org.id)
    if owners:
        if len(owners) == 1 and owners[0].name == target_name:
            return None, [], package_ids
        _blocked_name_matches(empty_by_name, [target_name], "target_code_already_used", blocked_reasons)
        return None, [
            _conflict(
                "target_code_already_used",
                code,
                target_name,
                [org.id for org in owners],
                package_ids,
            )
        ], []

    candidates = list(empty_by_name.get(target_name, ()))
    if not candidates:
        return None, [
            _conflict("no_matching_empty_organization", code, target_name, [], package_ids)
        ], []
    if len(candidates) > 1:
        _mark_blocked(blocked_reasons, candidates, "multiple_empty_organization_candidates")
        return None, [
            _conflict(
                "multiple_empty_organization_candidates",
                code,
                target_name,
                [org.id for org in candidates],
                package_ids,
            )
        ], []
    candidate = candidates[0]
    assignment = BackfillAssignment(
        organization_id=candidate.id,
        organization_name=candidate.name,
        code=code,
        package_ids=tuple(sorted(set(package_ids))),
    )
    return assignment, [], []


def _group_by_valid_target_code(
    pending_packages: Sequence[PendingAccountPackage], conflicts: list[BackfillConflict]
) -> dict[str, list[PendingAccountPackage]]:
    grouped: dict[str, list[PendingAccountPackage]] = defaultdict(list)
    for package in pending_packages:
        raw_code = _as_text(package.target_org_code)
        package_ids = [package.package_id]
        if not raw_code:
            conflicts.append(_conflict("missing_target_code", None, package.organization_name, [], package_ids))
            continue
        try:
            code = OrganizationCodeService.validate_admin_code(raw_code)
        except (TypeError, ValueError) as exc:
            detail = f"{_CONFLICT_DETAILS['invalid_target_code']}（{exc}）"
            conflicts.append(
                _conflict("invalid_target_code", raw_code, package.organization_name, [], package_ids, detail)
            )
            continue
        grouped[code].append(package)
    return dict(grouped)


def _resolve_claims(
    assignments: Sequence[BackfillAssignment],
    organization_by_id: Mapping[int, OrganizationRow],
    blocked_reasons: dict[int, str],
) -> tuple[list[BackfillAssignment], list[BackfillConflict]]:
    claims: dict[int, list[BackfillAssignment]] = defaultdict(list)
    for assignment in assignments:
        claims[assignment.organization_id].append(assignment)

    accepted: list[BackfillAssignment] = []
    conflicts: list[BackfillConflict] = []
    for organization_id in sorted(claims):
        claimed = claims[organization_id]
        if len(claimed) == 1:
            accepted.append(claimed[0])
            continue
        organization = organization_by_id[organization_id]
        _mark_blocked(blocked_reasons, [organization], "organization_claimed_by_multiple_target_codes")
        codes = sorted({item.code for item in claimed})
        for item in claimed:
            detail = (
                f"{_CONFLICT_DETAILS['organization_claimed_by_multiple_target_codes']}；"
                f"候选目标码: {', '.join(codes)}"
            )
            conflicts.append(
                _conflict(
                    "organization_claimed_by_multiple_target_codes",
                    item.code,
                    organization.name,
                    [organization_id],
                    item.package_ids,
                    detail,
                )
            )
    return accepted, conflicts


def build_backfill_plan(
    organizations: Sequence[OrganizationRow],
    pending_packages: Sequence[PendingAccountPackage],
) -> BackfillPlan:
    """从内存快照纯函数式规划：不访问数据库，产出回填目标与阻塞清单。"""
    organizations = tuple(organizations)
    pending_packages = tuple(pending_packages)
    empty_by_name: dict[str, list[OrganizationRow]] = defaultdict(list)
    organization_by_id = {org.id: org for org in organizations}
    for org in organizations:
        if org.is_empty_code:
            empty_by_name[org.name].append(org)

    owners_by_code, existing_code_blocking = _owners_index(organizations)
    blocked_reasons: dict[int, str] = {}
    conflicts: list[BackfillConflict] = []
    grouped = _group_by_valid_target_code(pending_packages, conflicts)

    candidate_assignments: list[BackfillAssignment] = []
    satisfied_ids: set[str] = set()
    for code in sorted(grouped):
        assignment, group_conflicts, satisfied = _resolve_package_group(
            code, grouped[code], empty_by_name, owners_by_code, blocked_reasons
        )
        conflicts.extend(group_conflicts)
        satisfied_ids.update(satisfied)
        if assignment is not None:
            candidate_assignments.append(assignment)

    assignments, claim_conflicts = _resolve_claims(candidate_assignments, organization_by_id, blocked_reasons)
    conflicts.extend(claim_conflicts)
    assignments.sort(key=lambda item: item.organization_id)
    conflicts.sort(key=_conflict_sort_key)

    assigned_ids = {item.organization_id for item in assignments}
    blocking = list(existing_code_blocking)
    for org in organizations:
        if not org.is_empty_code or org.id in assigned_ids:
            continue
        reason = blocked_reasons.get(org.id, "no_pending_package_evidence")
        blocking.append(
            BlockingManualConfirm(
                organization_id=org.id,
                organization_name=org.name,
                current_code=org.code,
                reason=reason,
                detail=_BLOCKING_DETAILS.get(reason, _BLOCKING_DETAILS["no_pending_package_evidence"]),
            )
        )
    blocking.sort(key=lambda item: (item.organization_id, item.reason))
    return BackfillPlan(
        organizations=organizations,
        pending_packages=pending_packages,
        assignments=tuple(assignments),
        conflicts=tuple(conflicts),
        blocking=tuple(blocking),
        already_satisfied_package_ids=tuple(sorted(satisfied_ids)),
    )


def plan_org_code_backfill(connection: Connection) -> BackfillPlan:
    """只读查询并规划安全回填目标、冲突与待人工确认清单。"""
    names = _table_names(connection)
    organizations = load_organizations(connection, names)
    pending_packages = load_pending_account_packages(connection, names)
    return build_backfill_plan(organizations, pending_packages)


def _apply_assignment(connection: Connection, assignment: BackfillAssignment) -> int:
    result = connection.execute(
        text(UPDATE_EMPTY_ORGANIZATION_CODE_SQL),
        {"organization_id": assignment.organization_id, "code": assignment.code},
    )
    return int(result.rowcount or 0)


def _read_organization_code(connection: Connection, organization_id: int) -> Optional[str]:
    row = connection.execute(
        text("SELECT code FROM organizations WHERE id = :organization_id"),
        {"organization_id": organization_id},
    ).first()
    return row[0] if row is not None else None


@dataclass(frozen=True)
class OrgCodeBackfillResult:
    """一次补齐执行结果（dry-run 仅报告计划）。"""

    dry_run: bool
    pending_account_packages: tuple[PendingAccountPackage, ...]
    assignments: tuple[BackfillAssignment, ...]
    conflicts: tuple[BackfillConflict, ...]
    blocking: tuple[BlockingManualConfirm, ...]
    already_satisfied_package_ids: tuple[str, ...]
    empty_organizations_before: int

    def summary(self) -> dict[str, int]:
        return {
            "dry_run": int(self.dry_run),
            "pending_account_packages": len(self.pending_account_packages),
            "empty_code_organizations_before": self.empty_organizations_before,
            "filled_from_pending_account_packages": len(self.assignments),
            "organizations_updated": 0 if self.dry_run else len(self.assignments),
            "already_satisfied_packages": len(self.already_satisfied_package_ids),
            "conflicts": len(self.conflicts),
            "blocking_manual_confirm": len(self.blocking),
            "invalid_existing_codes": sum(
                1 for item in self.blocking if item.reason in EXISTING_CODE_BLOCK_REASONS
            ),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "summary": self.summary(),
            "pending_account_packages": [item.to_dict() for item in self.pending_account_packages],
            "package_assignments": [item.to_dict() for item in self.assignments],
            "conflicts": [item.to_dict() for item in self.conflicts],
            "blocking_manual_confirm": [item.to_dict() for item in self.blocking],
            "already_satisfied_package_ids": list(self.already_satisfied_package_ids),
            "irreversible_note": IRREVERSIBLE_NOTE,
        }


def _log_result(log: logging.Logger, result: OrgCodeBackfillResult) -> None:
    log.info(
        "组织编码补齐%s统计: %s；%s",
        "预检" if result.dry_run else "执行",
        json.dumps(result.summary(), ensure_ascii=False, sort_keys=True),
        IRREVERSIBLE_NOTE,
    )
    if result.conflicts or result.blocking:
        log.warning(
            "组织编码补齐保留原值待人工确认: conflicts=%s blocking_manual_confirm=%s"
            "（详情请使用只读预检脚本 scan_pending_account_packages.py）",
            len(result.conflicts),
            len(result.blocking),
        )


def run_org_code_backfill(
    connection: Connection, *, dry_run: bool = False, log: Optional[logging.Logger] = None
) -> OrgCodeBackfillResult:
    """执行或演练组织编码补齐；仅执行带空码条件的 UPDATE，天然幂等。"""
    effective_log = log or logger
    plan = plan_org_code_backfill(connection)
    assignments: list[BackfillAssignment] = []
    conflicts = list(plan.conflicts)
    blocking = list(plan.blocking)
    for assignment in plan.assignments:
        if dry_run:
            assignments.append(assignment)
            continue
        updated = _apply_assignment(connection, assignment)
        if updated == 1:
            assignments.append(assignment)
            continue
        current_code = _read_organization_code(connection, assignment.organization_id)
        conflicts.append(
            _conflict(
                "conditional_update_skipped",
                assignment.code,
                assignment.organization_name,
                [assignment.organization_id],
                assignment.package_ids,
            )
        )
        blocking.append(
            BlockingManualConfirm(
                organization_id=assignment.organization_id,
                organization_name=assignment.organization_name,
                current_code=current_code,
                reason="conditional_update_skipped",
                detail=_BLOCKING_DETAILS["conditional_update_skipped"],
            )
        )
    result = OrgCodeBackfillResult(
        dry_run=dry_run,
        pending_account_packages=plan.pending_packages,
        assignments=tuple(assignments),
        conflicts=tuple(sorted(conflicts, key=_conflict_sort_key)),
        blocking=tuple(sorted(blocking, key=lambda item: (item.organization_id, item.reason))),
        already_satisfied_package_ids=plan.already_satisfied_package_ids,
        empty_organizations_before=len(plan.empty_organizations),
    )
    _log_result(effective_log, result)
    return result


@dataclass(frozen=True)
class OrgCodeBackfillScan:
    """只读扫描视图：在规划结果上附加包导出/回执台账及结构化报告。"""

    plan: BackfillPlan
    exported_package_ids: tuple[str, ...]
    receipt_package_ids: tuple[str, ...]

    @property
    def pending_packages(self) -> tuple[PendingAccountPackage, ...]:
        return self.plan.pending_packages

    @property
    def empty_organizations(self) -> tuple[OrganizationRow, ...]:
        return self.plan.empty_organizations

    @property
    def assignments(self) -> tuple[BackfillAssignment, ...]:
        return self.plan.assignments

    @property
    def conflicts(self) -> tuple[BackfillConflict, ...]:
        return self.plan.conflicts

    @property
    def blocking(self) -> tuple[BlockingManualConfirm, ...]:
        return self.plan.blocking

    @property
    def already_satisfied_package_ids(self) -> tuple[str, ...]:
        return self.plan.already_satisfied_package_ids

    def summary(self) -> dict[str, int]:
        return {
            "pending_account_packages": len(self.pending_packages),
            "empty_code_organizations": len(self.empty_organizations),
            "package_backfill_candidates": len(self.assignments),
            "already_satisfied_packages": len(self.already_satisfied_package_ids),
            "conflicts": len(self.conflicts),
            "blocking_manual_confirm": len(self.blocking),
            "invalid_existing_codes": sum(
                1 for item in self.blocking if item.reason in EXISTING_CODE_BLOCK_REASONS
            ),
        }

    def to_dict(self) -> dict[str, Any]:
        assignments_by_org = {item.organization_id: item for item in self.assignments}
        blocking_by_org = {item.organization_id: item for item in self.blocking}
        empty_organizations: list[dict[str, Any]] = []
        for org in self.empty_organizations:
            assignment = assignments_by_org.get(org.id)
            blocking = blocking_by_org.get(org.id)
            entry = org.to_dict()
            entry.update(
                {
                    "planned_action": (
                        "backfill_from_pending_package" if assignment is not None else "blocking_manual_confirm"
                    ),
                    "target_org_code": assignment.code if assignment is not None else None,
                    "package_ids": list(assignment.package_ids) if assignment is not None else [],
                    "blocking_reason": None if assignment is not None else (blocking.reason if blocking else None),
                }
            )
            empty_organizations.append(entry)
        return {
            "summary": self.summary(),
            "pending_account_packages": [item.to_dict() for item in self.pending_packages],
            "empty_code_organizations": empty_organizations,
            "package_assignments": [item.to_dict() for item in self.assignments],
            "conflicts": [item.to_dict() for item in self.conflicts],
            "blocking_manual_confirm": [item.to_dict() for item in self.blocking],
            "already_satisfied_package_ids": list(self.already_satisfied_package_ids),
        }


def scan_org_code_backfill(connection: Connection) -> OrgCodeBackfillScan:
    """只读扫描：在途包、待补/阻塞组织、包导出与回执台账。"""
    plan = plan_org_code_backfill(connection)
    names = _table_names(connection)
    return OrgCodeBackfillScan(
        plan=plan,
        exported_package_ids=load_exported_package_ids(connection, names),
        receipt_package_ids=load_receipt_package_ids(connection, names),
    )
