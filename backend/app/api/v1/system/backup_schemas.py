# -*- coding: utf-8 -*-
"""备份模块请求模型（自 backup.py 拆分）。"""
from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field


class CreateBackupRequest(BaseModel):
    """创建备份请求"""
    description: str = Field("手动备份", description="备份描述")
    include_uploads: bool = Field(True, description="是否包含上传文件")
    password: Optional[str] = Field(None, description="加密密码（可选）")
    target_dir: Optional[str] = Field(None, description="备份目标目录（可选，缺省用配置 backup_target_dir，再缺省用应用数据目录）")
    trigger: str = Field(
        "manual",
        description="触发来源：auto=自动（由 backup_interval_days 决定是否落盘）；manual=手动（无条件执行）",
    )


class RestoreBackupRequest(BaseModel):
    """恢复备份请求"""
    filename: str = Field(..., description="备份文件名")
    password: Optional[str] = Field(None, description="加密密码（加密备份必需）")
    allow_key_mismatch: bool = Field(
        False,
        description=(
            "备份的 PII 密钥指纹与本机不一致时是否强制恢复。默认 False："
            "拒绝并提示敏感字段将不可读；确认使用旧密钥时才可置 True。"
        ),
    )


class DeleteBackupRequest(BaseModel):
    """删除备份请求"""
    filename: str = Field(..., description="备份文件名")
