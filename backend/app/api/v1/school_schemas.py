# -*- coding: utf-8 -*-
"""学校模块请求/响应模型（自 school.py 拆分）。"""
from __future__ import annotations

from datetime import datetime
from typing import List, Optional

from pydantic import BaseModel


class SchoolBase(BaseModel):
    name: str
    code: Optional[str] = None
    type: Optional[str] = "primary"
    province: Optional[str] = None
    city: Optional[str] = None
    district: Optional[str] = None
    address: Optional[str] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    student_count: int = 0
    teacher_count: int = 0
    class_count: int = 0
    established_year: Optional[int] = None
    support_status: Optional[str] = "inactive"
    support_unit: Optional[str] = None
    support_start_date: Optional[datetime] = None
    support_end_date: Optional[datetime] = None
    principal: Optional[str] = None
    contact_phone: Optional[str] = None
    email: Optional[str] = None
    description: Optional[str] = None
    remarks: Optional[str] = None


class SchoolCreate(SchoolBase):
    pass


class SchoolUpdate(BaseModel):
    name: Optional[str] = None
    code: Optional[str] = None
    type: Optional[str] = None
    province: Optional[str] = None
    city: Optional[str] = None
    district: Optional[str] = None
    address: Optional[str] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    student_count: Optional[int] = None
    teacher_count: Optional[int] = None
    class_count: Optional[int] = None
    established_year: Optional[int] = None
    support_status: Optional[str] = None
    support_unit: Optional[str] = None
    support_start_date: Optional[datetime] = None
    support_end_date: Optional[datetime] = None
    principal: Optional[str] = None
    contact_phone: Optional[str] = None
    email: Optional[str] = None
    description: Optional[str] = None
    remarks: Optional[str] = None


class PaginatedSchoolResponse(BaseModel):
    items: List[dict]
    total: int
    page: int
    page_size: int


class SchoolProjectCreate(BaseModel):
    name: str
    phase: Optional[str] = "research"
    category: Optional[str] = None
    budget: float = 0
    actual_cost: float = 0
    start_date: Optional[datetime] = None
    end_date: Optional[datetime] = None
    description: Optional[str] = None
    remarks: Optional[str] = None


class SchoolProjectUpdate(BaseModel):
    name: Optional[str] = None
    phase: Optional[str] = None
    category: Optional[str] = None
    budget: Optional[float] = None
    actual_cost: Optional[float] = None
    start_date: Optional[datetime] = None
    end_date: Optional[datetime] = None
    description: Optional[str] = None
    remarks: Optional[str] = None
