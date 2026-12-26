"""基层单位端（B4）：仅限本单位视图。

- 只认 ``unit_admin`` / ``filler`` 且必须已绑定 ``unit_id``；
- 只能读取自己绑定的单位（不接受外部传入 unit_id，避免越权探测）；
- 汇总中心不能调用本端接口（``require_unit_principal`` 403）。
"""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.api.v1.deps import require_action
from app.core.compat_boundary import require_unit_principal
from app.core.database import get_db
from app.core.response import success_response
from app.core.security import get_current_user
from app.models.unit import Unit, UnitGrant

router = APIRouter(prefix="/unit", tags=["基层单位"])


@router.get("/me", dependencies=[Depends(require_action("units:read", module="units"))])
async def get_my_unit(
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """返回当前基层账号绑定的单位信息与本单位表单授权。"""
    principal_type = require_unit_principal(current_user)

    unit = db.query(Unit).filter(Unit.id == current_user.unit_id).first()
    if unit is None:
        raise HTTPException(status_code=404, detail="所属单位不存在")
    grants = db.query(UnitGrant).filter(UnitGrant.unit_id == unit.id).all()
    return success_response(
        {
            "unit": unit.to_dict(),
            "principal_type": principal_type,
            "grants": [grant.to_dict() for grant in grants],
        },
        message="成功",
    )
