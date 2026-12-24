"""补齐 app.services.permission_package_service 覆盖率缺口。

目标行：
- 145：export_package 收集启用组织（organizations_data.append）
- 411-453：_import_organizations 全分支（无 name 跳过 / 按 code 匹配更新 /
  按 name 匹配更新 / 无 code 更新 / 新建组织）
- 573-579：_import_user_legacy 组织关联恢复（按 ID 命中恢复 / 未命中置空）

db 使用 MagicMock 链式 mock；导出 ZIP 写入 tmp_path 真实校验内容。
"""

import json
import zipfile
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.services.permission_package_service import PermissionPackageService


class TestExportPackageOrganizations:
    def test_export_includes_active_organizations(self, tmp_path):
        db = MagicMock()
        q = db.query.return_value
        q.filter.return_value = q
        q.order_by.return_value.all.return_value = []  # RbacRole 列表为空
        org = SimpleNamespace(id=7, name="帮扶办", code="BF001", is_active=True)
        # all() 调用顺序（T08 起）：User(id,name) / RbacRole(id,name) /
        # Organization(id,code) 映射查询 ×3 → UserRole → UserPermission →
        # User(启用) → Organization(启用)
        q.all.side_effect = [[], [], [], [], [], [], [org]]

        with patch("app.utils.paths.get_uploads_path", return_value=tmp_path):
            svc = PermissionPackageService(db)
            result = svc.export_package(description="覆盖测试导出")

        assert result["success"] is True
        assert result["user_count"] == 0
        assert result["role_count"] == 0
        assert "1 个组织" in result["message"]

        with zipfile.ZipFile(result["file_path"], "r") as zf:
            orgs = json.loads(zf.read("data/organizations.json").decode("utf-8"))
        assert orgs == [{
            "id": 7,
            "name": "帮扶办",
            "code": "BF001",
            "org_type": None,
            "level": None,
            "parent_id": None,
            "is_active": True,
            "sort_order": 0,
        }]


class TestImportOrganizations:
    @staticmethod
    def _existing_org(**kw):
        base = {"code": None, "org_type": "乡镇", "level": 1, "is_active": True, "sort_order": 1}
        base.update(kw)
        return SimpleNamespace(**base)

    def test_all_branches(self):
        """v1.19.12 新契约：只匹配既有组织；不自动创建、不写组织编码、不改 level。"""
        db = MagicMock()
        q = db.query.return_value
        q.filter.return_value = q
        by_code = self._existing_org(code="CB")
        by_name_empty_code = self._existing_org(code="")
        by_name_no_code = self._existing_org(code=None)
        by_code_mismatch = self._existing_org(code="OTHER")
        # first() 顺序：
        # B(code 命中) → C(code 未中, name 命中但本机空码)
        # → D(无 code, name 命中无码) → E(code 未中, name 未中)
        # → F(code 命中但编码不一致)
        q.first.side_effect = [
            by_code,
            None, by_name_empty_code,
            by_name_no_code,
            None, None,
            by_code_mismatch,
        ]

        svc = PermissionPackageService(db)
        stats = svc._init_import_stats()
        stats, errors = svc._import_organizations(
            [
                {"code": "C0"},                                # 无 name → 跳过
                {"name": "B", "code": "CB", "sort_order": 5, "org_type": "县"},  # 按 code 匹配 → 更新
                {"name": "C", "code": "CC"},                   # 本机空码 → 拒绝由包补齐
                {"name": "D"},                                 # 无 code → 按 name 匹配 → 更新
                {"name": "E", "code": "CE", "org_type": "县"},  # 未命中 → 不建组织，记错
                {"name": "F", "code": "CF"},                   # 编码不一致 → 记错跳过
            ],
            stats,
            [],
        )

        assert stats["organizations_updated"] == 2
        assert stats["organizations_created"] == 0
        assert by_code.sort_order == 5
        assert by_code.org_type == "县"
        assert by_name_no_code.code is None  # 无 code 时不回写 code 字段
        assert by_name_empty_code.code == ""  # 空码也不补齐
        by_code_mismatch_unchanged = by_code_mismatch
        assert by_code_mismatch_unchanged.sort_order == 1
        assert len(errors) == 3
        assert any("缺少组织编码" in e for e in errors)
        assert any("在本机不存在" in e for e in errors)
        assert any("不一致" in e for e in errors)
        db.add.assert_not_called()
        db.flush.assert_not_called()


class TestImportUserLegacyOrgRestore:
    def test_org_found_restores_and_missing_org_clears(self):
        db = MagicMock()
        q = db.query.return_value
        q.filter.return_value = q
        user_hit = SimpleNamespace(
            username="u1", role="operator", permissions="", data_scope="org", organization_id=None,
        )
        user_miss = SimpleNamespace(
            username="u2", role="operator", permissions="", data_scope="org", organization_id=5,
        )
        org = SimpleNamespace(id=10)
        # first() 顺序：User(u1) → Organization(10) → User(u2) → Organization(99)
        q.first.side_effect = [user_hit, org, user_miss, None]

        svc = PermissionPackageService(db)
        stats = svc._init_import_stats()
        stats, errors = svc._import_user_legacy(
            [
                {"username": "u1", "organization_id": 10},
                {"username": "u2", "organization_id": 99},
            ],
            stats,
            [],
        )

        assert errors == []
        assert stats["user_legacy_updated"] == 2
        assert user_hit.organization_id == 10  # 组织 ID 命中 → 恢复关联
        assert user_miss.organization_id is None  # 组织 ID 未命中 → 置空
