# -*- coding: utf-8 -*-
"""用户模块请求模型（自 users.py 拆分，避免热点路由文件继续膨胀）。"""
from __future__ import annotations

from typing import Optional

from pydantic import BaseModel


class ProfileUpdate(BaseModel):
    """个人资料更新"""

    full_name: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    department: Optional[str] = None
    position: Optional[str] = None
    avatar: Optional[str] = None
    gender: Optional[str] = None
    birthday: Optional[str] = None
    address: Optional[str] = None
    remark: Optional[str] = None


class UserCreateBody(BaseModel):
    """创建用户请求体"""

    username: str
    password: str
    email: Optional[str] = None
    full_name: Optional[str] = None
    role: Optional[str] = "user"
    organization_id: Optional[int] = None
    data_scope: Optional[str] = "org"
    permissions: Optional[str] = ""  # 兼容旧格式，逗号分隔
    department: Optional[str] = None
    position: Optional[str] = None
    phone: Optional[str] = None
    is_active: Optional[bool] = True
    allowed_permissions: Optional[str] = None  # 新格式，JSON数组字符串


class UserPermissionsUpdate(BaseModel):
    """用户权限分配请求体"""

    role: Optional[str] = None
    organization_id: Optional[int] = None
    data_scope: Optional[str] = None
    permissions: Optional[str] = None
    is_active: Optional[bool] = None
    department: Optional[str] = None
    position: Optional[str] = None
    machine_binding_required: Optional[bool] = None
    allowed_permissions: Optional[str] = None


class UserUpdateBody(BaseModel):
    """更新用户基本信息请求体（不包含权限分配）"""

    email: Optional[str] = None
    full_name: Optional[str] = None
    phone: Optional[str] = None
    department: Optional[str] = None
    position: Optional[str] = None
    avatar: Optional[str] = None
    gender: Optional[str] = None
    birthday: Optional[str] = None
    address: Optional[str] = None
    remark: Optional[str] = None
    role: Optional[str] = None
    organization_id: Optional[int] = None
    data_scope: Optional[str] = None
    is_active: Optional[bool] = None


class ChangePasswordBody(BaseModel):
    """修改密码请求体"""

    old_password: str
    new_password: str


class AdminResetPasswordBody(BaseModel):
    """管理员重置密码请求体"""

    new_password: str


class StaffItem(BaseModel):
    """人员列表项"""

    id: int
    username: str
    name: str
    full_name: Optional[str] = None
    role: Optional[str] = None
    department: Optional[str] = None
    position: Optional[str] = None
    avatar: Optional[str] = None
