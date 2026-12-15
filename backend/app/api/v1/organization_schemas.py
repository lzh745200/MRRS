# -*- coding: utf-8 -*-
"""组织模块请求/响应模型（自 organization.py 拆分）。"""
from __future__ import annotations

from datetime import datetime
from typing import Any, List, Optional

from pydantic import BaseModel, ConfigDict, Field

from app.core.constants import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE


class OrganizationBase(BaseModel):
    name: str
    code: Optional[str] = None
    org_type: Optional[str] = None  # department 或 support_unit
    level: Optional[str] = None
    parent_id: Optional[int] = None
    contact_person: Optional[str] = None
    contact_phone: Optional[str] = None
    contact_email: Optional[str] = None
    address: Optional[str] = None
    is_active: bool = True
    description: Optional[str] = None
    sort_order: int = 0


class OrganizationCreate(OrganizationBase):
    pass


class OrganizationUpdate(BaseModel):
    name: Optional[str] = None
    code: Optional[str] = None
    org_type: Optional[str] = None
    level: Optional[str] = None
    parent_id: Optional[int] = None
    contact_person: Optional[str] = None
    contact_phone: Optional[str] = None
    contact_email: Optional[str] = None
    address: Optional[str] = None
    is_active: Optional[bool] = None
    description: Optional[str] = None
    sort_order: Optional[int] = None


class OrganizationSortItem(BaseModel):
    """组织排序项"""

    id: int
    sort_order: int


class BatchUpdateSortRequest(BaseModel):
    """批量更新排序请求"""

    items: List[OrganizationSortItem]


class OrganizationResponse(OrganizationBase):
    id: int
    level: Optional[Any] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


class OrganizationEnvelopeResponse(BaseModel):
    """单对象端点的标准信封响应（R7-F1，真实 HTTP 探测 2026-09-13）。

    create/update/get/my-organization 此前以裸 OrganizationResponse 返回，前端
    store 的 `res.code === 200 && res.data` 断言永不命中（org 业务编号 code 字段
    恰好占用顶层）：新建/更新组织后本地列表不插入、缓存树不失效；fetchOrganization
    / fetchMyOrganization 的 current.value 永不赋值。对齐 auth.LoginResponse 的
    信封模式；axios 拦截器会把 data.data 展开到顶层，Edit.vue 的顶层字段读取不受影响。
    """

    code: int = 200
    data: Optional[OrganizationResponse] = None
    message: str = ""


class OrganizationTreeNode(BaseModel):
    id: int
    name: str
    code: Optional[str] = None
    org_type: Optional[str] = None
    level: Optional[str] = None
    parent_id: Optional[int] = None
    is_active: bool
    children: List["OrganizationTreeNode"] = []

    model_config = ConfigDict(from_attributes=True)


class OrganizationListResponse(BaseModel):
    """分页响应"""

    items: List[OrganizationResponse] = []
    total: int = 0
    page: int = 1
    page_size: int = Field(DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE)
