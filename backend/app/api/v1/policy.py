"""
政策法规API
支持政策分类、文档管理、导入导出功能
"""

import io
import logging
import os
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional, cast

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import StreamingResponse
from starlette.responses import FileResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from ...core.cache import cache_manager
from ...core.database import get_db
from ...core.response import ok_list, success_response
from ...core.security import get_current_user
from ...models.policy import Policy, PolicyCategory, PolicyFavorite
from app.core.transaction import safe_commit
from app.api.v1.deps import require_action, require_policy_operator_role
from app.utils.upload_helper import save_upload_file
from app.services.work_log_service import write_work_log
from app.services.approval_workflow_service import (
    ApprovalWorkflowService,
    submit_entity_change_approval,
)
from app.services.approval_gate import open_change_approval, requires_approval

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/policies", tags=["政策法规"])

# 导出行数上限：防止无上限全量加载导致内存/响应体过大；超限提示缩小筛选范围
MAX_EXPORT_ROWS = 50000

# 真门禁：发布/归档的审批任务用该保留键携带"目标状态"
POLICY_TARGET_STATUS_KEY = "__target_status__"


def _assert_policy_writable(policy, current_user) -> None:
    """政策写操作归属守卫（W27 修复 W26-P0-3「政策写操作越权」）。

    ## 缺陷（W26 全栈检测确认）
    `update` / `delete` / `publish` / `archive` / `upload` 五个写端点此前只经过
    ``require_policy_operator_role()``（``api/v1/deps.py:31-38`` 的**函数体就是
    ``return None``**，放行全部已认证角色），随后用**裸 ID** 取记录：

        policy = db.query(Policy).filter(Policy.id == policy_id).first()

    因此任意 ``user`` 角色账号可改写 / 软删 / 发布 / 归档**他人创建的未发布草稿**
    （``viewer`` 被 ``ViewerReadOnlyMiddleware`` 拦在写方法之外，不受影响）。
    而软删在模块内没有恢复入口（``delete_policy`` 只置 ``is_active=False``，
    列表恒 ``filter(is_active)``）⇒ **越权即造成不可逆的政务资料丢失**。

    ## 修复口径
    写权限按「归属」收敛，与产品既定意图（``deps.py`` 文档："普通用户的政策法规
    功能与管理员完全一致"）兼容 —— 每个用户仍可完整增删改查**自己**的政策：

    * 管理员（``is_admin``：super_admin / admin / is_superuser）→ 全部可写；
    * 普通用户 → 仅可写 ``created_by == 本人`` 的记录；
    * 其余（含 ``created_by`` 为空的历史脏数据）→ **fail-closed 403**。

    读侧早已是正确口径（``get_policy`` 的 ``is_admin or status=='active' or
    created_by==me``），本次把写侧补齐，消除"读得比我改不得"的不对称。

    Raises:
        HTTPException(403): 非管理员试图写他人政策。
    """
    from app.core.permission_utils import is_admin

    if is_admin(current_user):
        return
    creator = getattr(policy, "created_by", None)
    if creator is not None and creator == getattr(current_user, "id", None):
        return
    raise HTTPException(status_code=403, detail="无权修改他人创建的政策")


def _assert_policy_readable(policy, current_user) -> None:
    """政策读操作归属守卫（2026-11-07 深度审计 P1「附件 IDOR」）。

    与 ``get_policy`` 的可见性口径保持一致：管理员 / 已发布（status=active）/
    创建人本人可读；其余（含他人草稿、已软删、created_by 为空的历史脏数据）
    fail-closed。附件预览与下载此前只按裸 ID 取记录，任意登录用户可按 id
    读取他人未发布草稿的正文或附件，本函数把读侧补齐。
    """
    from app.core.permission_utils import is_admin

    if is_admin(current_user):
        return
    if getattr(policy, "is_active", True) is False:
        raise HTTPException(status_code=404, detail="政策不存在")
    if (getattr(policy, "status", "") or "") == "active":
        return
    if getattr(policy, "created_by", None) == getattr(current_user, "id", None):
        return
    raise HTTPException(status_code=403, detail="无权查看该政策")


def _apply_policy_approval_result(db: Session, task) -> None:
    """审批通过后**真正应用**政策状态变更（W27 真门禁）。

    ## 为什么需要它
    原实现是空函数 ``_ = (db, task)``：审批「通过/驳回」对政策零效果，而
    publish/archive 在提交时已即时改状态 —— 审批中心纯装饰（W26 检测 C2）。

    ## change_data 约定（由 publish/archive 在门控路径写入）
    ``{POLICY_TARGET_STATUS_KEY: "active"|"invalid", "title": ...}``

    目标状态白名单校验，非法值只记 WARNING 不写库；政策不存在则放弃。
    """
    data = getattr(task, "change_data", None) or {}
    target = data.get(POLICY_TARGET_STATUS_KEY)
    policy_id = getattr(task, "entity_id", None)
    if target not in ("active", "invalid"):
        logger.warning(
            "政策审批回写：非法目标状态 %r（task=%s）", target, getattr(task, "id", None)
        )
        return
    if policy_id is None:
        logger.warning("政策审批回写：任务缺少 entity_id（task=%s）", getattr(task, "id", None))
        return
    policy = db.query(Policy).filter(Policy.id == policy_id).first()
    if policy is None:
        logger.warning(
            "政策审批回写：记录不存在，放弃（policy_id=%s task=%s）",
            policy_id, getattr(task, "id", None),
        )
        return
    setattr(policy, "status", target)
    db.flush()


ApprovalWorkflowService.register_entity_apply_handler("policy", _apply_policy_approval_result)

# ==================== 辅助函数 ====================


async def _invalidate_policy_list_cache():
    """清空政策列表缓存（含按用户隔离的缓存键 policies:list:{user_id}）"""
    await cache_manager.delete("policies:list")
    try:
        await cache_manager.delete_by_prefix("policies:list:")
    except Exception:
        logger.debug("清空政策列表前缀缓存失败", exc_info=True)


def _level_display_map() -> Dict[str, str]:
    return {
        "national": "国家级",
        "provincial": "省级",
        "municipal": "市级",
        "county": "县级",
        "military": "专项",
        "central_military": "中央部署",
        "theater": "区域",
        "army": "重点",
        "division": "单元",
    }


def _status_display_map() -> Dict[str, str]:
    return {"draft": "草稿", "active": "有效", "invalid": "失效"}


def _safe_isoformat(val) -> Optional[str]:
    """安全地将日期值转为 ISO 格式字符串"""
    if val is None:
        return None
    try:
        if hasattr(val, "isoformat"):
            return val.isoformat()
        return str(val)
    except (TypeError, AttributeError) as e:
        logger.debug(f"日期格式化失败: {e}")
        return str(val) if val else None


def _resolve_safe_upload_path(candidate: str) -> str:
    """把客户端传入的附件 URL/路径解析为上传目录内的绝对路径。

    - ``/uploads/xxx`` → 当前数据空间 uploads 根目录之下的绝对路径；
    - 其余值按普通路径处理（绝对 / 相对均可）。

    **包含性校验**：候选路径归一化（``realpath``，解析 ``..`` 与符号链接）后
    必须位于当前数据空间 uploads 根目录（``realpath``）之内，否则抛 400。
    写入（``_apply_attachments``）与读取（preview / download）共用同一实现：
    写入侧拦截 ``/uploads/../../etc/passwd`` 之类的目录穿越与任意绝对路径落库，
    读取侧拦截历史脏数据被 ``FileResponse`` 读出去（纵深防御）。
    Windows 下用 ``normcase`` 统一大小写与分隔符后再比较。

    Raises:
        HTTPException: 400 —— 路径为空或落在上传目录之外。
    """
    from app.utils.paths import get_runtime_uploads_path

    raw = (candidate or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="附件路径不能为空")

    base_upload = os.path.abspath(str(get_runtime_uploads_path()))
    if raw.startswith("/uploads/"):
        rel = raw[len("/uploads/"):].replace("/", os.sep)
        local = os.path.join(base_upload, rel)
    else:
        local = os.path.abspath(raw)

    base = os.path.normcase(os.path.realpath(base_upload))
    resolved = os.path.normcase(os.path.realpath(local))
    try:
        inside = os.path.commonpath([resolved, base]) == base
    except ValueError:  # pragma: no cover - Windows 跨盘符时不存在公共路径
        inside = False
    if not inside:
        logger.warning("拒绝上传目录之外的附件路径: %s", candidate)
        raise HTTPException(status_code=400, detail="非法的附件路径：文件必须位于上传目录内")
    return os.path.normpath(local)


def _apply_attachments(policy: Policy, urls) -> None:
    """将前端附件URL列表映射到政策附件字段。

    行为：
    - 全部 clean URL 以 JSON 数组字符串写入 ``policy.attachment_urls``（支持多附件）。
    - 首个 URL 仍映射到 ``file_path/file_type/file_size``，向后兼容预览/下载主文件。
    - 当 urls 为空（None / [] / 全空白字符串）时清空全部附件字段，
      以支持「删除全部附件」的保存。
    """
    import json
    import os as _os

    clean = [u for u in (urls or []) if isinstance(u, str) and u.strip()]
    if not clean:
        # 清空分支：删除全部附件
        policy.attachment_urls = None
        policy.file_path = None
        policy.file_type = None
        policy.file_size = 0
        return

    # 首个 URL 映射主文件：先做包含性校验（越界即 400，不产生任何字段变更）
    local = _resolve_safe_upload_path(clean[0])

    # 多附件：完整列表落库
    policy.attachment_urls = json.dumps(clean, ensure_ascii=False)
    policy.file_path = local
    ext = _os.path.splitext(local)[1].lower().lstrip(".")
    policy.file_type = ext or None
    try:
        policy.file_size = _os.path.getsize(local) if _os.path.exists(local) else 0
    except OSError:
        policy.file_size = 0


def _policy_to_frontend(policy: Policy, include_content: bool = True) -> Dict[str, Any]:
    """将数据库 Policy 对象转换为前端期望的格式。

    ``include_content=False`` 供**列表端点**使用：``content`` 是无长度上限的
    ``Text`` 全文，列表页并不渲染它（详情走 ``GET /policies/{policy_id}``，
    前端 ``views/policies/Detail.vue`` 用 ``sanitizeHtml`` + ``v-html`` 渲染），
    返回它只会放大响应体。详情/创建/更新端点保持默认 True 不变。
    """
    level_val = str(policy.level) if policy.level else ""
    status_val = str(policy.status) if policy.status else "draft"
    category_val = str(policy.category) if policy.category else ""

    # 前端需要的 category_name / level_name / status_name
    level_names = _level_display_map()
    status_names = _status_display_map()

    result: Dict[str, Any] = {
        "id": policy.id,
        "title": policy.title,
        "code": policy.code,
        "summary": policy.summary,
        "keywords": policy.keywords,
        # 分类 & 层级
        "category": category_val,
        "category_name": (
            "专项政策" if category_val == "military" else "地方政策" if category_val == "local" else category_val
        ),
        "organization_level": level_val,
        "level": level_val,
        "level_name": level_names.get(level_val, level_val),
        # 状态
        "status": status_val,
        "status_name": status_names.get(status_val, status_val),
        # 日期
        "publish_date": _safe_isoformat(policy.issue_date) or _safe_isoformat(policy.created_at),
        "issue_date": _safe_isoformat(policy.issue_date),
        "effective_date": _safe_isoformat(policy.effective_date),
        # 发布信息
        "issuing_authority": policy.issuing_authority,
        "department": policy.issuing_authority,  # 前端使用 department 显示
        "document_number": policy.code,
        # 附件（URL 形式，供前端展示/下载）
        "attachment_urls": _attachment_urls_of(policy),
        # 附件文件类型（下载时拼接扩展名用）
        "file_type": policy.file_type,
        # 统计
        "view_count": policy.view_count or 0,
        "download_count": policy.download_count or 0,
        # 时间
        "created_at": _safe_isoformat(policy.created_at),
        "updated_at": _safe_isoformat(policy.updated_at),
    }
    if include_content:
        result["content"] = policy.content or ""
    return result


# ==================== Pydantic模型 ====================


class PolicyCategoryBase(BaseModel):
    name: str
    code: Optional[str] = None
    parent_id: Optional[int] = None
    description: Optional[str] = None
    sort_order: int = 0
    is_active: bool = True


class PolicyCategoryCreate(PolicyCategoryBase):
    pass


class PolicyCategoryResponse(PolicyCategoryBase):
    id: int
    created_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


class PolicyCreateRequest(BaseModel):
    """创建/更新政策请求（兼容前端字段）"""

    title: str
    content: Optional[str] = None
    category: Optional[str] = None
    organization_level: Optional[str] = None
    level: Optional[str] = None
    status: Optional[str] = "draft"
    publish_date: Optional[str] = None
    effective_date: Optional[str] = None
    expiry_date: Optional[str] = None
    issuing_authority: Optional[str] = None
    document_number: Optional[str] = None
    code: Optional[str] = None
    summary: Optional[str] = None
    keywords: Optional[str] = None
    attachment_urls: Optional[List[str]] = None


class PolicyUpdateRequest(BaseModel):
    """更新政策请求"""

    title: Optional[str] = None
    content: Optional[str] = None
    category: Optional[str] = None
    organization_level: Optional[str] = None
    level: Optional[str] = None
    status: Optional[str] = None
    publish_date: Optional[str] = None
    effective_date: Optional[str] = None
    expiry_date: Optional[str] = None
    issuing_authority: Optional[str] = None
    document_number: Optional[str] = None
    code: Optional[str] = None
    summary: Optional[str] = None
    keywords: Optional[str] = None
    attachment_urls: Optional[List[str]] = None


# ==================== 政策分类API ====================


@router.get("/categories")
async def get_categories(
    parent_id: Optional[int] = None,
    is_active: Optional[bool] = None,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
    response: Any = None,
):
    """获取政策分类列表 —— 兼容前端两种调用方式"""
    try:
        query = db.query(PolicyCategory)
        if parent_id is not None:
            query = query.filter(PolicyCategory.parent_id == parent_id)
        if is_active is not None:
            query = query.filter(PolicyCategory.is_active == is_active)
        cats = query.order_by(PolicyCategory.sort_order, PolicyCategory.id).all()
        # 有分类数据时同样返回统一 envelope（此前裸列表与信封混用，前端需兼容两种结构）
        if cats:
            return success_response(
                data=[
                    {
                        "id": c.id,
                        "name": c.name,
                        "code": c.code,
                        "parent_id": c.parent_id,
                        "description": c.description,
                        "sort_order": c.sort_order,
                        "is_active": c.is_active,
                        "created_at": c.created_at.isoformat() if c.created_at else None,
                    }
                    for c in cats
                ]
            )
    except (ValueError, TypeError, AttributeError) as e:
        logger.warning(f"查询分类表失败: {e}")

    # 返回前端期望的静态分类配置
    return success_response(data={
        "military": {
            "label": "专项政策",
            "levels": [
                {"value": "central_military", "label": "中央部署"},
                {"value": "theater", "label": "区域"},
                {"value": "army", "label": "重点"},
                {"value": "division", "label": "单元"},
            ],
        },
        "local": {
            "label": "地方政策",
            "levels": [
                {"value": "national", "label": "国家级"},
                {"value": "provincial", "label": "省级"},
                {"value": "municipal", "label": "市级"},
                {"value": "county", "label": "县级"},
            ],
        },
    })


@router.get("/categories/tree")
async def get_category_tree(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    """获取政策分类树形结构"""
    try:
        categories = (
            db.query(PolicyCategory)
            .filter(PolicyCategory.is_active == True)  # noqa: E712
            .order_by(PolicyCategory.sort_order, PolicyCategory.id)
            .all()
        )

        cat_map: Dict[int, Dict[str, Any]] = {
            cast(int, cat.id): {
                "id": cat.id,
                "name": cat.name,
                "code": cat.code,
                "parent_id": cat.parent_id,
                "children": [],
            }
            for cat in categories
        }

        tree: List[Dict[str, Any]] = []
        for cat in categories:
            node = cat_map[cast(int, cat.id)]
            if cat.parent_id and cat.parent_id in cat_map:
                cat_map[cat.parent_id]["children"].append(node)
            else:
                tree.append(node)
        return success_response(data=tree)
    except (ValueError, TypeError, KeyError) as e:
        logger.warning(f"获取分类树失败: {e}")
        return success_response(data=[])


@router.post(
    "/categories",
    dependencies=[Depends(require_action("policies:write", module="policies"))],
)
async def create_category(
    data: PolicyCategoryCreate,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """创建政策分类（2026-11-07 审计 P2：全局字典写操作需管理员）"""
    require_policy_operator_role(current_user)
    from app.core.permission_utils import is_admin

    if not is_admin(current_user):
        raise HTTPException(status_code=403, detail="仅管理员可维护政策分类")
    if data.code:
        existing = db.query(PolicyCategory).filter(PolicyCategory.code == data.code).first()
        if existing:
            raise HTTPException(status_code=400, detail="分类编码已存在")

    category = PolicyCategory(**data.model_dump())
    db.add(category)
    safe_commit(db)
    db.refresh(category)
    return success_response(
        data={"id": category.id, "name": category.name, "code": category.code},
        message="成功",
    )


@router.put(
    "/categories/{category_id}",
    dependencies=[Depends(require_action("policies:write", module="policies"))],
)
async def update_category(
    category_id: int,
    data: PolicyCategoryCreate,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """更新政策分类（2026-11-07 审计 P2：全局字典写操作需管理员）"""
    require_policy_operator_role(current_user)
    from app.core.permission_utils import is_admin

    if not is_admin(current_user):
        raise HTTPException(status_code=403, detail="仅管理员可维护政策分类")
    category = db.query(PolicyCategory).filter(PolicyCategory.id == category_id).first()
    if not category:
        raise HTTPException(status_code=404, detail="分类不存在")

    for key, value in data.model_dump(exclude_unset=True).items():
        setattr(category, key, value)
    safe_commit(db)
    db.refresh(category)
    return success_response(
        data={"id": category.id, "name": category.name, "code": category.code},
        message="成功",
    )


@router.delete(
    "/categories/{category_id}",
    dependencies=[Depends(require_action("policies:write", module="policies"))],
)
async def delete_category(
    category_id: int,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """删除政策分类（2026-11-07 审计 P2：全局字典写操作需管理员）"""
    require_policy_operator_role(current_user)
    from app.core.permission_utils import is_admin

    if not is_admin(current_user):
        raise HTTPException(status_code=403, detail="仅管理员可维护政策分类")
    category = db.query(PolicyCategory).filter(PolicyCategory.id == category_id).first()
    if not category:
        raise HTTPException(status_code=404, detail="分类不存在")

    children = db.query(PolicyCategory).filter(
        PolicyCategory.parent_id == category_id,
        PolicyCategory.is_active == True  # noqa: E712 -- SQLAlchemy boolean filter
    ).count()
    if children > 0:
        raise HTTPException(status_code=400, detail="该分类下有子分类，无法删除")

    db.delete(category)
    safe_commit(db)
    return success_response(message="删除成功")


# ==================== 统计 API ====================


def _accumulate_policy_stats(rows) -> tuple[Dict[str, int], Dict[str, int], int, int]:
    """把「分类 x 级别」聚合行累加成军事/地方两组计数。

    统计列以 count 为标签。mypy 按 typeshed 把 Row.count 推断成 tuple.count 方法
    （Callable），运行期它其实是该列的值；这里统一走 row._mapping 取列值，
    既消除静态误判又与历史行为完全等价。抽成模块级函数便于用真实 Row 回归。
    """
    military_levels: Dict[str, int] = {}
    local_levels: Dict[str, int] = {}
    military_total = 0
    local_total = 0

    for stat in rows:
        cat = str(stat.category) if stat.category else ""
        lvl = str(stat.level) if stat.level else "unknown"
        count = int(stat._mapping["count"])

        if cat == "military":
            military_total += count
            military_levels[lvl] = military_levels.get(lvl, 0) + count
        else:
            local_total += count
            local_levels[lvl] = local_levels.get(lvl, 0) + count

    return military_levels, local_levels, military_total, local_total


@router.get("/statistics")
async def get_policy_statistics(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    """获取政策统计数据（前端 Category.vue 使用）

    优化：使用数据库聚合查询替代 Python 循环，避免 N+1 查询问题
    """
    from sqlalchemy import func

    # 使用数据库聚合查询，一次性获取所有统计数据
    stats = (
        db.query(Policy.category, Policy.level, func.count(Policy.id).label("count"))
        .group_by(Policy.category, Policy.level)
        .all()
    )

    military_levels, local_levels, military_total, local_total = _accumulate_policy_stats(stats)

    return success_response(
        data={
            "military": {"total": military_total, "levels": military_levels},
            "local": {"total": local_total, "levels": local_levels},
        }
    )


# ==================== 导入导出API ====================


@router.get("/import/template")
async def download_import_template():
    """下载政策导入模板（委托 ExcelTemplateService）"""
    from fastapi.responses import Response
    from app.services.excel_template_service import ExcelTemplateService
    content = ExcelTemplateService().generate_policy_template()
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename*=UTF-8''policy_import_template.xlsx"},
    )


@router.post(
    "/import",
    dependencies=[Depends(require_action("policies:write", module="policies"))],
)
async def import_policies(
    file: UploadFile = File(...),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    从 Excel 导入政策
    前端调用 POST /policies/import
    返回格式: { imported: int, errors: list }
    """
    require_policy_operator_role(current_user)
    from ...services.policy_import_service import import_policies_from_excel

    # nosec:upload-limit 委托 policy_import_service（R2 第二层已加 10MB 分块上限 +
    # 1000 行上限，见 policy_import_service.import_policies_from_excel）
    result = await import_policies_from_excel(file, db, current_user)
    # 数据变更自动创建审批任务：政策批量导入进入待审批板块（审计留痕）
    imported = (result or {}).get("imported", 0) if isinstance(result, dict) else 0
    failed = (result or {}).get("failed", len((result or {}).get("errors", []))) if isinstance(result, dict) else 0
    approval_task_id = submit_entity_change_approval(
        db,
        entity_type="policy",
        entity_id=0,
        submitter_id=current_user.id,
        title=f"政策批量导入：成功 {imported} 条，失败 {failed} 条",
        change_data={"imported": imported, "failed": failed},
    )
    if isinstance(result, dict):
        result["approval_task_id"] = approval_task_id
    return result


# 保留旧路径做兼容


@router.post(
    "/import/excel",
    dependencies=[Depends(require_action("policies:write", module="policies"))],
)
async def import_policies_excel(
    file: UploadFile = File(...),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """从 Excel 导入政策（旧路径兼容）"""
    require_policy_operator_role(current_user)
    return await import_policies(file=file, current_user=current_user, db=db)


def _build_export_workbook(policies_list: List[Policy]):
    """构建导出 Excel 工作簿（PDF/WPS/Excel 共用）"""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    level_display = _level_display_map()
    status_display = _status_display_map()

    wb = Workbook()
    ws = wb.active
    ws.title = "政策法规"

    headers = [
        "序号",
        "政策标题",
        "政策文号",
        "分类",
        "政策级别",
        "发布机关",
        "发布日期",
        "生效日期",
        "状态",
        "关键词",
    ]
    header_fill = PatternFill(start_color="4472C4", end_color="4472C4", fill_type="solid")

    for col, header in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col, value=header)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")

    from app.utils.export_safety import sanitize_row

    for idx, policy in enumerate(policies_list, 1):
        level_val = str(policy.level) if policy.level else ""
        status_val = str(policy.status) if policy.status else "draft"
        cat = str(policy.category) if policy.category else ""
        ws.append(
            sanitize_row([
                idx,
                policy.title,
                policy.code or "",
                ("专项政策" if cat == "military" else "地方政策" if cat == "local" else cat),
                level_display.get(level_val, level_val),
                policy.issuing_authority or "",
                policy.issue_date.strftime("%Y-%m-%d") if policy.issue_date else "",
                (policy.effective_date.strftime("%Y-%m-%d") if policy.effective_date else ""),
                status_display.get(status_val, status_val),
                policy.keywords or "",
            ])
        )

    widths = {
        "A": 8,
        "B": 50,
        "C": 20,
        "D": 12,
        "E": 12,
        "F": 20,
        "G": 15,
        "H": 15,
        "I": 12,
        "J": 30,
    }
    for col_letter, w in widths.items():
        ws.column_dimensions[col_letter].width = w

    return wb


def _query_policies_for_export(
    db: Session, params: dict, current_user=None
) -> List[Policy]:
    """根据筛选条件查询要导出的政策（2026-11-07 审计：与列表共用可见性口径）。

    非管理员导出时必须与列表一致：只看未删除且（已发布或本人创建）的政策，
    否则草稿/软删记录会经导出/PDF 正文链路泄露给任意登录用户。
    """
    query = db.query(Policy)
    if params.get("category"):
        query = query.filter(Policy.category == params["category"])
    if params.get("organization_level"):
        query = query.filter(Policy.level == params["organization_level"])
    if params.get("status"):
        query = query.filter(Policy.status == params["status"])
    if params.get("search"):
        kw = params["search"]
        query = query.filter((Policy.title.contains(kw)) | (Policy.keywords.contains(kw)))
    if current_user is not None:
        from app.core.permission_utils import is_admin

        if not is_admin(current_user):
            from sqlalchemy import or_

            query = query.filter(
                Policy.is_active.is_(True),
                or_(
                    Policy.status == "active",
                    Policy.created_by == getattr(current_user, "id", None),
                ),
            )
    rows = query.order_by(Policy.created_at.desc()).limit(MAX_EXPORT_ROWS + 1).all()
    if len(rows) > MAX_EXPORT_ROWS:
        raise HTTPException(
            status_code=400,
            detail=f"导出行数超过上限（{MAX_EXPORT_ROWS}），请缩小筛选范围后重试",
        )
    return rows


def _build_policies_pdf(policies_list: List[Policy]) -> bytes:
    """构建政策列表 PDF（reportlab + Adobe CID 中文字体，离线可用）"""
    from datetime import datetime as _dt

    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    try:
        pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
        _FONT = "STSong-Light"
    except Exception as exc:  # noqa: BLE001 - 兜底但必须留痕
        logger.warning('_build_policies_pdf 兜底失败（已降级）: %s', exc, exc_info=True)
        _FONT = "Helvetica"

    level_display = _level_display_map()
    status_display = _status_display_map()

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "PdfTitle", parent=styles["Title"], fontName=_FONT, fontSize=16,
        alignment=TA_CENTER, spaceAfter=6,
    )
    head_style = ParagraphStyle(
        "PdfHead", parent=styles["Normal"], fontName=_FONT, fontSize=11,
        alignment=TA_CENTER, spaceAfter=10,
    )
    foot_style = ParagraphStyle(
        "PdfFoot", parent=styles["Normal"], fontName=_FONT, fontSize=8, textColor=colors.grey,
    )

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=landscape(A4),
        rightMargin=12 * mm, leftMargin=12 * mm, topMargin=14 * mm, bottomMargin=14 * mm,
        title="帮扶政策清单",
    )
    story = []
    story.append(Paragraph("帮扶政策清单", title_style))
    story.append(Paragraph(
        f"导出时间：{_dt.now().strftime('%Y-%m-%d %H:%M')}    共 {len(policies_list)} 条",
        head_style,
    ))
    story.append(Spacer(1, 6))

    headers = ["序号", "政策标题", "政策文号", "分类", "级别", "发布机关", "发布日期", "状态", "关键词"]
    data = [headers]
    for idx, p in enumerate(policies_list, 1):
        level_val = str(p.level) if p.level else ""
        status_val = str(p.status) if p.status else "draft"
        cat = str(p.category) if p.category else ""
        data.append([
            str(idx),
            str(p.title or ""),
            str(p.code or ""),
            ("专项政策" if cat == "military" else "地方政策" if cat == "local" else cat),
            level_display.get(level_val, level_val),
            str(p.issuing_authority or ""),
            p.issue_date.strftime("%Y-%m-%d") if p.issue_date else "",
            status_display.get(status_val, status_val),
            str(p.keywords or ""),
        ])

    table = Table(data, repeatRows=1)
    table.setStyle(TableStyle([
        ("FONTNAME", (0, 0), (-1, -1), _FONT),
        ("FONTSIZE", (0, 0), (-1, -1), 8),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#2E6B55")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#B8C6BE")),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F2F7F4")]),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    story.append(table)

    # ── 政策正文：每条政策一节，输出完整内容而非仅清单 ──
    detail_title_style = ParagraphStyle(
        "PdfDetailTitle", parent=styles["Heading2"], fontName=_FONT, fontSize=13,
        spaceBefore=14, spaceAfter=4,
    )
    detail_meta_style = ParagraphStyle(
        "PdfDetailMeta", parent=styles["Normal"], fontName=_FONT, fontSize=9,
        textColor=colors.grey, spaceAfter=4,
    )
    detail_body_style = ParagraphStyle(
        "PdfDetailBody", parent=styles["Normal"], fontName=_FONT, fontSize=10,
        leading=16, firstLineIndent=20,
    )
    for idx, p in enumerate(policies_list, 1):
        # R20 复审(中)：reportlab 按 mini-HTML 解析，标题含 < & 时 500 → 统一转义
        from xml.sax.saxutils import escape as _xml_escape
        story.append(Paragraph(f"{idx}. {_xml_escape(p.title or '未命名政策')}", detail_title_style))
        meta_parts = []
        if p.code:
            meta_parts.append(f"文号：{p.code}")
        if p.issuing_authority:
            meta_parts.append(f"发布机关：{p.issuing_authority}")
        if p.issue_date:
            meta_parts.append(f"发布日期：{p.issue_date.strftime('%Y-%m-%d')}")
        if p.effective_date:
            meta_parts.append(f"生效日期：{p.effective_date.strftime('%Y-%m-%d')}")
        if meta_parts:
            # R20 复审(中)补：meta 行的文号/发文机关同为用户可控字段，与标题/正文
            # 同一 mini-HTML 注入面 —— 拼接后统一转义（分隔符「　　」无元字符，语义不变）
            story.append(Paragraph(_xml_escape("　　".join(meta_parts)), detail_meta_style))
        content = (p.content or "").strip()
        if content:
            import re as _re
            # 去 HTML 标签（正文可能为富文本），按段落输出
            plain = _re.sub(r"<[^>]+>", "\n", content)
            for para in plain.splitlines():
                para = para.strip()
                if para:
                    story.append(Paragraph(_xml_escape(para), detail_body_style))
        else:
            story.append(Paragraph("（暂无正文内容）", detail_meta_style))
        if p.file_path:
            story.append(Paragraph("※ 该政策含附件原文，请在系统详情页下载查看。", detail_meta_style))

    story.append(Spacer(1, 8))
    story.append(Paragraph("— 帮扶管理信息系统自动导出 —", foot_style))

    doc.build(story)
    return buffer.getvalue()


@router.get("/export/excel")
async def export_policies_excel(
    category: Optional[str] = None,
    organization_level: Optional[str] = None,
    status: Optional[str] = None,
    search: Optional[str] = None,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """导出政策到 Excel"""
    policies_list = _query_policies_for_export(
        db,
        {
            "category": category,
            "organization_level": organization_level,
            "status": status,
            "search": search,
        },
        current_user=current_user,
    )
    wb = _build_export_workbook(policies_list)

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)

    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=policies.xlsx"},
    )


@router.get("/export/pdf")
async def export_policies_pdf(
    category: Optional[str] = None,
    organization_level: Optional[str] = None,
    status: Optional[str] = None,
    search: Optional[str] = None,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """导出政策列表为真实 PDF 文档"""
    policies_list = _query_policies_for_export(
        db,
        {
            "category": category,
            "organization_level": organization_level,
            "status": status,
            "search": search,
        },
        current_user=current_user,
    )
    pdf_bytes = _build_policies_pdf(policies_list)

    return StreamingResponse(
        io.BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={"Content-Disposition": "attachment; filename=policies_export.pdf"},
    )


@router.get("/export/wps")
async def export_policies_wps(
    category: Optional[str] = None,
    organization_level: Optional[str] = None,
    status: Optional[str] = None,
    search: Optional[str] = None,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """导出政策列表为 WPS 兼容表格（xlsx，WPS/Excel 均可打开）"""
    policies_list = _query_policies_for_export(
        db,
        {
            "category": category,
            "organization_level": organization_level,
            "status": status,
            "search": search,
        },
        current_user=current_user,
    )
    wb = _build_export_workbook(policies_list)

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)

    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=policies_export_wps.xlsx"},
    )


@router.get("/types")
async def get_policy_types(db: Session = Depends(get_db)):
    """获取政策类型选项 — 合并预定义类型与数据库中的实际分类"""
    # 预定义政策类型
    types: List[Dict[str, Any]] = [
        {"value": "military", "label": "专项政策"},
        {"value": "local", "label": "地方政策"},
        {"value": "national", "label": "国家政策"},
        {"value": "provincial", "label": "省级政策"},
        {"value": "municipal", "label": "市级政策"},
        {"value": "county", "label": "县级政策"},
        {"value": "other", "label": "其他"},
    ]

    # 尝试从数据库中获取已有的政策分类（如果 PolicyCategory 模型已启用）
    try:
        categories = db.query(PolicyCategory).filter(PolicyCategory.is_active == True).all()  # noqa: E712
        if categories:
            db_types: List[Dict[str, Any]] = [
                {"value": c.code or c.name, "label": c.name} for c in categories
            ]
            # 合并去重：数据库分类优先
            existing_codes = {t["value"] for t in types}
            for dt in db_types:
                if dt["value"] not in existing_codes:
                    types.append(dt)
    except Exception:
        logger.debug("获取政策分类时出错，使用预定义类型")

    return success_response(data=types)


@router.get("/options/levels")
async def get_level_options():
    """获取政策级别选项"""
    return success_response(data=[
        {"value": "national", "label": "国家级"},
        {"value": "provincial", "label": "省级"},
        {"value": "municipal", "label": "市级"},
        {"value": "county", "label": "县级"},
        {"value": "military", "label": "专项"},
    ])


@router.get("/options/statuses")
async def get_status_options():
    """获取政策状态选项"""
    return success_response(data=[
        {"value": "active", "label": "有效"},
        {"value": "invalid", "label": "失效"},
        {"value": "draft", "label": "草稿"},
    ])


# ==================== 文件上传与预览 API ====================


@router.post(
    "/{policy_id}/upload",
    dependencies=[Depends(require_action("policies:write", module="policies"))],
)
async def upload_policy_file(
    policy_id: int,
    file: UploadFile = File(...),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """上传政策附件文件（支持 pdf/doc/docx/pptx）

    落盘逻辑统一收口到 ``app.utils.upload_helper.save_upload_file``
    （分块流式 + 滚动大小校验 + 路径安全），本函数仅保留政策特有契约：
    操作员角色校验、DB 字段回写（file_path/file_size/file_type）与返回体形状。
    """
    require_policy_operator_role(current_user)

    policy = db.query(Policy).filter(Policy.id == policy_id).first()
    if not policy:
        raise HTTPException(status_code=404, detail="政策不存在")
    _assert_policy_writable(policy, current_user)

    # 扩展名（用于回写 file_type，与历史行为一致：存小写扩展名而非 MIME）
    _orig_name = file.filename or ""
    ext = _orig_name.rsplit(".", 1)[-1].lower() if "." in _orig_name else ""
    _ts = int(datetime.now().timestamp())
    # 文件名加短 uuid：秒级时间戳不足以区分同秒两次上传（同一 policy 覆盖同一路径，
    # 后者截断前者）。save_upload_file 在显式传入 name_generator 时不会自动补 uuid。
    _nonce = uuid.uuid4().hex[:6]

    file_info = await save_upload_file(
        file,
        "policies",
        allowed_extensions={"pdf", "doc", "docx", "pptx"},
        name_generator=lambda _orig, _ext: f"policy_{policy_id}_{_ts}_{_nonce}.{_ext}",
    )

    # 更新数据库
    setattr(policy, "file_path", file_info["file_path"])
    setattr(policy, "file_size", file_info["file_size"])
    setattr(policy, "file_type", ext)
    safe_commit(db)

    return success_response(
        message="上传成功",
        data={
            "file_path": file_info["file_path"],
            "file_size": file_info["file_size"],
            "file_type": ext,
        },
    )


@router.get("/{policy_id}/preview")
async def preview_policy_file(
    policy_id: int,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """预览政策附件文件（返回文件流或HTML）"""
    import os

    policy = db.query(Policy).filter(Policy.id == policy_id).first()
    if not policy:
        raise HTTPException(status_code=404, detail="政策不存在")
    # 可见性守卫（审计 P1）：附件预览同样不得绕过草稿/软删口径
    _assert_policy_readable(policy, current_user)

    # 纵深防御：历史脏数据可能带越界的 file_path，包含性校验失败即 400（不读盘）
    safe_file_path = _resolve_safe_upload_path(policy.file_path) if policy.file_path else None

    if not safe_file_path or not os.path.exists(safe_file_path):
        # 没有附件，返回正文内容作HTML预览
        # 安全基线（W1-T4）：用户可控的 title/content 必须 HTML 转义，防存储型 XSS
        import html as _html

        safe_title = _html.escape(policy.title or "")
        safe_content = _html.escape(policy.content or "无内容")
        html = f"<html><body><h1>{safe_title}</h1><div>{safe_content}</div></body></html>"
        return StreamingResponse(
            io.BytesIO(html.encode("utf-8")),
            media_type="text/html",
        )

    ext = (policy.file_type or "").lower()
    filename = os.path.basename(safe_file_path)

    if ext == "pdf":
        return FileResponse(
            path=safe_file_path,
            media_type="application/pdf",
            filename=filename,
        )
    elif ext in ("doc", "docx"):
        # 使用 mammoth 将 docx 转换为 HTML
        try:
            import mammoth

            with open(safe_file_path, "rb") as f:
                result = mammoth.convert_to_html(f)
            html_style = "body{font-family:SimSun,serif;padding:20px;max-width:800px;margin:0 auto}"
            # W1-T4：title 为用户可控输入，转义；mammoth 产物保持原样
            safe_title = __import__("html").escape(policy.title or "")
            html = (
                f"<html><head><meta charset='utf-8'><style>{html_style}</style></head>"
                f"<body><h2>{safe_title}</h2>{result.value}</body></html>"
            )
            return StreamingResponse(
                io.BytesIO(html.encode("utf-8")),
                media_type="text/html",
            )
        except ImportError:  # pragma: no cover - 可选依赖未安装时的功能降级分支
            # mammoth 未安装，返回下载
            return FileResponse(
                path=safe_file_path,
                media_type="application/octet-stream",
                filename=filename,
            )
        except Exception as _conv_err:  # 损坏/非法文档转换失败 → 回退下载而非 500
            logger.warning("政策附件 doc/docx 转换失败，回退下载: %s (%s)", safe_file_path, _conv_err)
            return FileResponse(
                path=safe_file_path,
                media_type="application/octet-stream",
                filename=filename,
            )
    else:
        # 其他类型直接下载
        return FileResponse(
            path=safe_file_path,
            media_type="application/octet-stream",
            filename=filename,
        )


@router.get("/{policy_id}/download")
async def download_policy_file(
    policy_id: int,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """下载政策附件"""
    policy = db.query(Policy).filter(Policy.id == policy_id).first()
    if not policy:
        raise HTTPException(status_code=404, detail="政策不存在")
    # 可见性守卫（审计 P1）：下载同样不得绕过草稿/软删口径
    _assert_policy_readable(policy, current_user)
    if not policy.file_path:
        raise HTTPException(status_code=404, detail="附件文件不存在")
    # 纵深防御：越界的 file_path（历史脏数据）一律 400，绝不交给 FileResponse
    safe_file_path = _resolve_safe_upload_path(policy.file_path)
    if not os.path.exists(safe_file_path):
        raise HTTPException(status_code=404, detail="附件文件不存在")

    # W2-T6：原子递增（UPDATE x=x+1），消除并发读-改-写丢更新。
    # 2026-10-29 审计：这是一次 GET 内的写库（破坏幂等/缓存语义，属业务上的下载计数）。
    # 真正危险的不是"有副作用"，而是**计数写库失败会让下载本身 500** —— 用户点下载
    # 却报错，只为一条统计。这里把计数降级为 best-effort：失败只记日志，照常下发文件。
    try:
        from sqlalchemy import func

        db.query(Policy).filter(Policy.id == policy_id).update(
            {Policy.download_count: func.coalesce(Policy.download_count, 0) + 1}
        )
        safe_commit(db)
    except Exception as exc:  # noqa: BLE001 - 计数失败不得阻断下载
        logger.warning("政策附件下载计数失败 policy_id=%s: %s", policy_id, exc)
        try:
            db.rollback()
        except Exception as rb:  # pragma: no cover - 回滚失败不影响后续
            logger.debug("下载计数回滚失败: %s", rb)

    return FileResponse(
        path=safe_file_path,
        media_type="application/octet-stream",
        filename=os.path.basename(safe_file_path),
    )


# ==================== 批量操作 API ====================


@router.post(
    "/batch-delete",
    dependencies=[Depends(require_action("policies:write", module="policies"))],
)
async def batch_delete_policies(data: dict, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    """批量删除政策"""
    require_policy_operator_role(current_user)
    raw_ids = data.get("ids", [])
    if not raw_ids:
        raise HTTPException(status_code=400, detail="未提供要删除的ID")
    if not isinstance(raw_ids, list):
        raise HTTPException(status_code=422, detail="ids 必须是数组")
    ids: List[int] = []
    for rid in raw_ids:
        if isinstance(rid, bool) or not isinstance(rid, int):
            raise HTTPException(status_code=422, detail="ids 只能包含正整数")
        if rid <= 0:
            raise HTTPException(status_code=422, detail="ids 只能包含正整数")
        ids.append(rid)
    if len(ids) > 1000:
        raise HTTPException(status_code=422, detail="单次最多删除1000条")

    policies = db.query(Policy).filter(Policy.id.in_(ids)).all()
    # W26-P0-3 补漏（2026-11-07 审计 P0）：批量删除此前用裸 ID 物理删除，
    # 任意 user 角色即可抹掉全库政策。改为逐条归属校验（任一不可写即整体
    # 403，fail-closed），并统一软删（与单删一致），保留可追溯性。
    for policy in policies:
        _assert_policy_writable(policy, current_user)

    deleted = 0
    for policy in policies:
        policy.is_active = False
        deleted += 1
    safe_commit(db)
    await _invalidate_policy_list_cache()
    # FTS 索引同步 + 逐条审计（软删不再物理删除）
    from app.services.policy_fts_service import remove_policy_from_fts

    for policy in policies:
        try:
            remove_policy_from_fts(db, policy.id)
        except Exception:
            logger.warning("政策 FTS 索引同步失败（不影响主流程）", exc_info=True)
        try:
            write_work_log(
                db,
                "policy",
                "delete",
                policy.id,
                f"批量删除政策: {policy.title}",
                user_id=current_user.id,
                username=getattr(current_user, "username", ""),
            )
        except Exception:
            logger.debug("记录工作日志失败", exc_info=True)
    # 数据变更自动创建审批任务：政策批量删除进入待审批板块（审计留痕）
    approval_task_id = submit_entity_change_approval(
        db,
        entity_type="policy",
        entity_id=0,
        submitter_id=current_user.id,
        title=f"政策批量删除：{deleted} 条",
        change_data={"deleted": True, "deleted_count": deleted, "ids": ids},
    )
    return success_response(
        message=f"成功删除{deleted}条政策",
        data={"deleted": deleted, "approval_task_id": approval_task_id},
    )


# ==================== 政策CRUD API ====================


@router.get("")
async def get_policies(
    # 前端参数 (store 发送)
    skip: Optional[int] = Query(None, description="偏移量"),
    limit: Optional[int] = Query(None, ge=1, le=200, description="数量限制"),
    category: Optional[str] = Query(None, description="分类: military/local"),
    organization_level: Optional[str] = Query(None, description="组织层级"),
    search: Optional[str] = Query(None, description="搜索关键字"),
    order_by: Optional[str] = Query(None, description="排序字段"),
    order_desc: Optional[bool] = Query(None, description="是否降序"),
    # 年度/文号筛选
    year: Optional[int] = Query(None, description="发布年度筛选"),
    document_code: Optional[str] = Query(None, description="文号筛选"),
    # 兼容旧参数
    page: Optional[int] = Query(None, ge=1),
    page_size: Optional[int] = Query(None, ge=1, le=200),
    keyword: Optional[str] = Query(None),
    level: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """获取政策列表 —— 兼容前端 skip/limit 和旧 page/page_size 参数

    数据权限：已发布(active)政策为公共参考数据全员可见；
    草稿/失效政策仅创建人（或管理员）可见。
    """
    from app.core.permission_utils import is_admin

    _is_admin = is_admin(current_user)
    _cache_key = f"policies:list:{current_user.id if not _is_admin else 'admin'}"
    _no_filter = not any([category, organization_level, search, order_by, year, document_code, keyword, level, status])
    _is_default_page = skip in (None, 0) and limit in (None, 20) and page is None
    if _no_filter and _is_default_page:
        cached = await cache_manager.get(_cache_key)
        if cached is not None:
            return cached

    query = db.query(Policy).filter(Policy.is_active == True)  # noqa: E712

    # 数据权限：已发布政策公共可见；其余仅本人（管理员全量）
    if not _is_admin:
        from sqlalchemy import or_

        query = query.filter(
            or_(
                Policy.status == "active",
                Policy.created_by == current_user.id,
            )
        )

    # 关键字搜索
    kw = search or keyword
    if kw:
        query = query.filter((Policy.title.contains(kw)) | (Policy.code.contains(kw)) | (Policy.keywords.contains(kw)))
    # 分类过滤
    if category:
        query = query.filter(Policy.category == category)
    # 层级过滤
    lvl = organization_level or level
    if lvl:
        query = query.filter(Policy.level == lvl)
    # 状态过滤
    if status:
        query = query.filter(Policy.status == status)
    # 年度筛选
    if year:
        from sqlalchemy import extract

        query = query.filter(extract("year", Policy.issue_date) == year)
    # 文号筛选
    if document_code:
        query = query.filter(Policy.code.contains(document_code))

    total = query.count()

    # 排序

    sort_col: Any = Policy.created_at
    if order_by == "publish_date":
        sort_col = Policy.issue_date
    elif order_by == "title":
        sort_col = Policy.title
    if order_desc is False:
        query = query.order_by(sort_col.asc())
    else:
        query = query.order_by(sort_col.desc())

    # 分页
    if skip is not None:
        offset = max(skip, 0)
        lim = limit or 10
    elif page is not None:
        offset = (page - 1) * (page_size or 20)
        lim = page_size or 20
    else:
        offset = 0
        lim = limit or 20

    items = query.offset(offset).limit(lim).all()

    items_list = [_policy_to_frontend(p, include_content=False) for p in items]
    result = ok_list(items=items_list, total=total, page=(offset // lim) + 1 if lim else 1, page_size=lim)
    if _no_filter and _is_default_page:
        await cache_manager.set(_cache_key, result, ttl=300)
    return result


@router.get("/{policy_id}/related")
async def get_related_policies(
    policy_id: int,
    limit: int = Query(5, ge=1, le=20),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """获取相关政策（仅展示已发布政策或本人创建的政策）"""
    from app.core.permission_utils import is_admin
    from sqlalchemy import or_

    policy = db.query(Policy).filter(Policy.id == policy_id).first()
    if not policy:
        raise HTTPException(status_code=404, detail="政策不存在")

    query = db.query(Policy).filter(Policy.id != policy_id)
    if not is_admin(current_user):
        query = query.filter(
            or_(
                Policy.status == "active",
                Policy.created_by == current_user.id,
            )
        )
    if policy.category:
        query = query.filter(Policy.category == policy.category)
    related = query.order_by(Policy.created_at.desc()).limit(limit).all()
    return success_response(data=[_policy_to_frontend(p, include_content=False) for p in related])


@router.get("/search")
async def search_policies(
    q: str = Query("", description="搜索关键词"),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """全文检索帮扶政策（FTS5 + 关键词高亮）

    数据权限：非管理员仅能看到已发布(active)政策或本人创建的政策。
    """
    from app.core.permission_utils import is_admin
    from app.services.policy_fts_service import search_policies_fts

    results = search_policies_fts(db, q, limit=limit, offset=offset)
    if not is_admin(current_user):
        if results:
            ids = [r["id"] for r in results]
            visible = {
                pid
                for pid, status, creator in db.query(
                    Policy.id, Policy.status, Policy.created_by
                ).filter(Policy.id.in_(ids)).all()
                if status == "active" or creator == current_user.id
            }
            results = [r for r in results if r["id"] in visible]
    return ok_list(results, len(results), query=q)


@router.get("/{policy_id}")
async def get_policy(
    policy_id: int,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """获取政策详情

    数据权限：已发布(active)政策公共可见；草稿/失效政策仅创建人或管理员可见。
    """
    from app.core.permission_utils import is_admin

    policy = db.query(Policy).filter(Policy.id == policy_id).first()
    if not policy:
        raise HTTPException(status_code=404, detail="政策不存在")

    if not is_admin(current_user):
        if policy.status != "active" and policy.created_by != current_user.id:
            raise HTTPException(status_code=403, detail="无权访问该政策")

    # W2-T6：原子递增
    from sqlalchemy import func

    db.query(Policy).filter(Policy.id == policy_id).update(
        {Policy.view_count: func.coalesce(Policy.view_count, 0) + 1}
    )
    safe_commit(db)

    return success_response(data=_policy_to_frontend(policy))


@router.post(
    "",
    dependencies=[Depends(require_action("policies:write", module="policies"))],
)
async def create_policy(  # noqa: C901
    data: PolicyCreateRequest,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """创建政策"""
    require_policy_operator_role(current_user)
    try:
        issue_date = None
        effective_date = None
        if data.publish_date:
            try:
                issue_date = datetime.fromisoformat(data.publish_date)
            except (ValueError, TypeError):
                logger.warning("Invalid publish_date format: %s", data.publish_date)
        if data.effective_date:
            try:
                effective_date = datetime.fromisoformat(data.effective_date)
            except (ValueError, TypeError):
                logger.warning("Invalid effective_date format: %s", data.effective_date)

        policy = Policy(
            title=data.title,
            content=data.content or "",
            category=data.category or "local",
            level=data.organization_level or data.level or "national",
            status=data.status or "draft",
            issuing_authority=data.issuing_authority,
            code=data.document_number or data.code,
            issue_date=issue_date,
            effective_date=effective_date,
            summary=data.summary,
            keywords=data.keywords,
            created_by=current_user.id,
            organization_id=getattr(current_user, "organization_id", None),
        )
        if data.attachment_urls:
            _apply_attachments(policy, data.attachment_urls)
        db.add(policy)
        safe_commit(db)
        db.refresh(policy)
        await _invalidate_policy_list_cache()
        # FTS 索引同步（先确保 FTS 表存在，避免首条记录静默丢失索引）
        from app.services.policy_fts_service import ensure_fts_table, sync_policy_to_fts
        try:
            ensure_fts_table(db)
        except Exception:
            logger.warning("FTS 表初始化失败", exc_info=True)
        try:
            sync_policy_to_fts(db, cast(int, policy.id))
        except Exception:
            logger.warning("政策 FTS 索引同步失败（不影响主流程）", exc_info=True)
        # 审计日志
        try:
            write_work_log(db, "policy", "create", policy.id, f"创建政策: {policy.title}",
                           user_id=current_user.id, username=getattr(current_user, "username", ""))
        except Exception:
            logger.debug("记录工作日志失败", exc_info=True)
        return success_response(data=_policy_to_frontend(policy))
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"创建政策失败: {e}")
        raise HTTPException(status_code=500, detail="创建政策失败，请稍后重试或联系管理员")


def _coerce_date_fields(update_data: dict) -> None:
    """将字符串日期字段转换为 datetime; 非法值移除"""
    for date_field in ["issue_date", "effective_date"]:
        if date_field in update_data and isinstance(update_data[date_field], str):
            try:
                update_data[date_field] = datetime.fromisoformat(update_data[date_field])
            except (ValueError, TypeError):
                update_data.pop(date_field)


def _filter_valid_columns(policy_cls, update_data: dict):
    """剔除模型不存在的字段; 返回 attachment_urls"""
    attachment_urls = update_data.pop("attachment_urls", None)
    valid_columns = {col.name for col in policy_cls.__table__.columns}
    for key in list(update_data.keys()):
        if key not in valid_columns:
            update_data.pop(key)
    return attachment_urls


@router.put(
    "/{policy_id}",
    dependencies=[Depends(require_action("policies:write", module="policies"))],
)
async def update_policy(
    policy_id: int,
    data: PolicyUpdateRequest,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """更新政策"""
    require_policy_operator_role(current_user)
    policy = db.query(Policy).filter(Policy.id == policy_id).first()
    if not policy:
        raise HTTPException(status_code=404, detail="政策不存在")
    _assert_policy_writable(policy, current_user)

    try:
        update_data = data.model_dump(exclude_unset=True)

        field_mapping = {
            "organization_level": "level",
            "document_number": "code",
            "publish_date": "issue_date",
        }

        for frontend_key, db_key in field_mapping.items():
            if frontend_key in update_data:
                update_data[db_key] = update_data.pop(frontend_key)

        # 处理日期字段
        _coerce_date_fields(update_data)

        # 移除模型不存在的字段（如 URL 预处理的 attachment_urls）
        attachment_urls = _filter_valid_columns(Policy, update_data)
        if attachment_urls is not None:
            _apply_attachments(policy, attachment_urls)

        for key, value in update_data.items():
            setattr(policy, key, value)

        safe_commit(db)
        db.refresh(policy)
        await _invalidate_policy_list_cache()
        # FTS 索引同步（先确保 FTS 表存在，避免首条记录静默丢失索引）
        from app.services.policy_fts_service import ensure_fts_table, sync_policy_to_fts
        try:
            ensure_fts_table(db)
        except Exception:
            logger.warning("FTS 表初始化失败", exc_info=True)
        try:
            sync_policy_to_fts(db, cast(int, policy.id))
        except Exception:
            logger.warning("政策 FTS 索引同步失败（不影响主流程）", exc_info=True)
        # 审计日志
        try:
            write_work_log(db, "policy", "update", policy.id, f"更新政策: {policy.title}",
                           user_id=current_user.id, username=getattr(current_user, "username", ""))
        except Exception:
            logger.debug("记录工作日志失败", exc_info=True)
        return success_response(data=_policy_to_frontend(policy))
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"更新政策失败 (id={policy_id}): {e}")
        raise HTTPException(status_code=500, detail="更新政策失败，请稍后重试或联系管理员")


@router.delete(
    "/{policy_id}",
    dependencies=[Depends(require_action("policies:write", module="policies"))],
)
async def delete_policy(
    policy_id: int,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """删除政策（软删除）"""
    require_policy_operator_role(current_user)
    policy = db.query(Policy).filter(Policy.id == policy_id).first()
    if not policy:
        raise HTTPException(status_code=404, detail="政策不存在")
    _assert_policy_writable(policy, current_user)

    policy.is_active = False
    safe_commit(db)
    await _invalidate_policy_list_cache()
    # FTS 索引同步
    from app.services.policy_fts_service import remove_policy_from_fts
    remove_policy_from_fts(db, policy_id)
    # 审计日志
    try:
        write_work_log(db, "policy", "delete", policy_id, f"删除政策: {policy.title}",
                       user_id=current_user.id, username=getattr(current_user, "username", ""))
    except Exception:
        logger.debug("记录工作日志失败", exc_info=True)
    return success_response(message="删除成功")


@router.post(
    "/{policy_id}/publish",
    dependencies=[Depends(require_action("policies:write", module="policies"))],
)
async def publish_policy(
    policy_id: int,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """发布政策

    W27 真门禁：非管理员的发布请求**不即时生效**，登记待审批任务；审批通过后由
    ``_apply_policy_approval_result`` 写入 ``status="active"``，驳回则状态不变。
    管理员直通（单机运维闭环）。
    """
    require_policy_operator_role(current_user)
    policy = db.query(Policy).filter(Policy.id == policy_id).first()
    if not policy:
        raise HTTPException(status_code=404, detail="政策不存在")
    _assert_policy_writable(policy, current_user)

    if requires_approval(current_user):
        pending_task_id = open_change_approval(
            db,
            current_user=current_user,
            entity_type="policy",
            entity_id=policy_id,
            title=f"政策发布：{policy.title}",
            change_data={POLICY_TARGET_STATUS_KEY: "active", "title": policy.title},
            original_data={"status": policy.status, "title": policy.title},
        )
        return success_response(
            data={"id": policy_id, "approval_task_id": pending_task_id,
                  "pending_approval": True},
            message="发布已提交审批，审批通过后生效",
        )

    setattr(policy, "status", "active")
    safe_commit(db)
    await _invalidate_policy_list_cache()
    # W27：管理员直通不建伪任务（变更已生效）
    return success_response(data={"id": policy_id}, message="发布成功")


@router.post(
    "/{policy_id}/archive",
    dependencies=[Depends(require_action("policies:write", module="policies"))],
)
async def archive_policy(
    policy_id: int,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """归档政策

    W27 真门禁：同 publish —— 非管理员的归档请求进入审批门。
    """
    require_policy_operator_role(current_user)
    policy = db.query(Policy).filter(Policy.id == policy_id).first()
    if not policy:
        raise HTTPException(status_code=404, detail="政策不存在")
    _assert_policy_writable(policy, current_user)

    if requires_approval(current_user):
        pending_task_id = open_change_approval(
            db,
            current_user=current_user,
            entity_type="policy",
            entity_id=policy_id,
            title=f"政策归档：{policy.title}",
            change_data={POLICY_TARGET_STATUS_KEY: "invalid", "title": policy.title},
            original_data={"status": policy.status, "title": policy.title},
        )
        return success_response(
            data={"id": policy_id, "approval_task_id": pending_task_id,
                  "pending_approval": True},
            message="归档已提交审批，审批通过后生效",
        )

    setattr(policy, "status", "invalid")
    safe_commit(db)
    await _invalidate_policy_list_cache()
    # W27：管理员直通不建伪任务
    return success_response(data={"id": policy_id}, message="归档成功")


# ==================== 收藏API ====================


@router.post(
    "/{policy_id}/favorite",
    dependencies=[Depends(require_action("policies:write", module="policies"))],
)
async def add_favorite(
    policy_id: int,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """收藏政策（仅能为当前登录用户收藏，忽略客户端传入的 user_id 以防 IDOR）"""
    user_id = current_user.id
    policy = db.query(Policy).filter(Policy.id == policy_id).first()
    if not policy:
        raise HTTPException(status_code=404, detail="政策不存在")

    existing = (
        db.query(PolicyFavorite)
        .filter(PolicyFavorite.policy_id == policy_id, PolicyFavorite.user_id == user_id)
        .first()
    )
    if existing:
        raise HTTPException(status_code=400, detail="已收藏该政策")

    favorite = PolicyFavorite(policy_id=policy_id, user_id=user_id)
    db.add(favorite)
    safe_commit(db)
    return success_response(message="收藏成功")


@router.delete(
    "/{policy_id}/favorite",
    dependencies=[Depends(require_action("policies:write", module="policies"))],
)
async def remove_favorite(
    policy_id: int,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """取消收藏（仅能取消当前登录用户的收藏，忽略客户端传入的 user_id 以防 IDOR）"""
    user_id = current_user.id
    favorite = (
        db.query(PolicyFavorite)
        .filter(PolicyFavorite.policy_id == policy_id, PolicyFavorite.user_id == user_id)
        .first()
    )
    if not favorite:
        raise HTTPException(status_code=404, detail="未收藏该政策")

    db.delete(favorite)
    safe_commit(db)
    return success_response(message="取消收藏成功")


@router.get("/user/{user_id}/favorites")
async def get_user_favorites(
    user_id: int,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """获取用户收藏的政策（仅允许查看自己的收藏，防止越权读取他人数据）"""
    if user_id != current_user.id:
        raise HTTPException(status_code=403, detail="只能查看自己的收藏")
    favorites = db.query(PolicyFavorite).filter(PolicyFavorite.user_id == user_id).all()
    policy_ids = [f.policy_id for f in favorites]
    if not policy_ids:
        return success_response(data=[])
    items = db.query(Policy).filter(Policy.id.in_(policy_ids)).all()
    return success_response(data=[_policy_to_frontend(p, include_content=False) for p in items])


def _attachment_urls_of(policy: Policy) -> list:
    """政策附件以 URL 形式输出（/uploads/xxx），供前端展示与下载。

    优先解析 ``policy.attachment_urls``（JSON 数组字符串，容错非法 JSON/非列表），
    返回全部 URL；解析为空时回退基于 ``file_path`` 的归一化逻辑（保持
    ``/uploads/...`` 出站形态）。
    """
    import json
    import os as _os

    raw = getattr(policy, "attachment_urls", None)
    if raw:
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, list):
            urls = [u for u in parsed if isinstance(u, str) and u.strip()]
            if urls:
                return urls

    fp = getattr(policy, "file_path", None)
    if not fp:
        return []

    from app.utils.paths import get_runtime_uploads_path

    normalized = _os.path.normpath(_os.path.abspath(fp))
    base = _os.path.normpath(_os.path.abspath(str(get_runtime_uploads_path())))
    if normalized.startswith(base):
        rel = _os.path.relpath(normalized, base).replace(_os.sep, "/")
        return [f"/uploads/{rel}"]
    return [fp]


# ==================== 回收站（W27 P1）====================
# 政策删除是软删（is_active=False），此前无恢复通道 —— 误删只能改库。
# 放在文件末尾：`/batch-restore`、`/batch-purge` 必须晚于 `/batch-delete`
# 与全部 `/{policy_id}/...` 路由注册，避免被动态段捕获。
from app.api.v1.recycle_bin import register_recycle_bin_routes as _register_recycle  # noqa: E402
from app.models.policy import Policy as _Policy  # noqa: E402

_register_recycle(router, model=_Policy, resource="政策")
