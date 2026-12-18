"""上级恢复下级数据包后「拷贝副本并下发」：服务层 + API 端点（v1.19.9）。

需求：上级恢复（导入完成）下级上报的数据包后，可将恢复后的数据包拷贝出来并
下发给对应的下级用户（副本归属来源下级单位，下级用户在本单位数据包列表可见、
可下载/导入；上级也可下载副本交付介质）。

覆盖：
- ``DataPackageService.distribute_package``：仅 imported 可下发；目标单位解析
  （``manifest.org_code`` / 显式 target_org_id）；越权 403；源文件缺失 409；
  幂等复用既有副本；拷贝校验和比对；拷贝失败 500；清理半成品；data_types 兜底；
- 端点 ``POST /api/v1/data-packages/{id}/distribute``：非管理员 403、包不存在 404、
  无权组织 404、成功写审计、业务异常状态码透传。

弱断言自查：把 `status_value != imported` 判定去掉，``test_rejects_not_imported``
必须失败；把校验和比对去掉，``test_checksum_mismatch_aborts_and_cleans`` 必须失败；
把 `org.id not in allowed_org_ids` 判定去掉，``test_forbidden_target_org`` 必须失败。
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from app.core.exceptions import BusinessError
from app.models.data_package import PackageStatus
from app.services import data_package_service as svc_mod
from app.services.data_package_service import DataPackageService

TARGET = SimpleNamespace(id=20, code="C001", name="下级单位")
SOURCE_ORG = SimpleNamespace(id=10, code="S001", name="上级单位")


class _SeqQuery:
    """按预设结果返回的最小查询替身（filter 链式无副作用）。"""

    def __init__(self, first_item, all_items):
        self._first = first_item
        self._all = all_items

    def filter(self, *args, **kwargs):
        return self

    def first(self):
        return self._first

    def all(self):
        return list(self._all)


class _FakeDB:
    """记录 add/commit/refresh 的最小会话替身。"""

    def __init__(self, first_item=None, all_items=()):
        self.first_item = first_item
        self.all_items = list(all_items)
        self.added = []
        self.commits = 0
        self.refreshed = []

    def query(self, model):
        return _SeqQuery(self.first_item, self.all_items)

    def add(self, obj):
        self.added.append(obj)

    def refresh(self, obj):
        self.refreshed.append(obj)
        if getattr(obj, "id", None) is None:
            obj.id = 555

    def commit(self):
        self.commits += 1


class _OrgService:
    def __init__(self, by_id=None, by_code=None):
        self.by_id = by_id
        self.by_code = by_code

    def get_organization(self, org_id):
        return self.by_id

    def get_organization_by_code(self, code):
        return self.by_code


@pytest.fixture(autouse=True)
def _commit_to_fake_db(monkeypatch):
    """safe_commit 落到替身会话的 commit（不触真实库）。"""

    def _commit(db):
        db.commit()

    monkeypatch.setattr(svc_mod, "safe_commit", _commit)


def _make_service(tmp_path, db, org_service=None):
    svc = DataPackageService.__new__(DataPackageService)
    svc.db = db
    svc.upload_dir = str(tmp_path / "uploads")
    Path(svc.upload_dir).mkdir(parents=True, exist_ok=True)
    svc.org_service = org_service or _OrgService(by_id=TARGET, by_code=TARGET)
    return svc


def _source_package(tmp_path, **overrides):
    src = tmp_path / "source.zip"
    src.write_bytes(b"PK\x03\x04source-package-bytes")
    checksum = "sha256:" + hashlib.sha256(src.read_bytes()).hexdigest()
    data = dict(
        id=7,
        package_code="IMP-7",
        org_id=10,
        status=PackageStatus.imported,
        manifest={"org_code": "C001", "data_types": ["villages"]},
        file_path=str(src),
        checksum=checksum,
        data_types=["villages"],
        record_count=3,
        version="1.0",
    )
    data.update(overrides)
    return SimpleNamespace(**data)


# ── 服务层：成功路径 ────────────────────────────────────────────────────


def test_distribute_success_copies_and_creates_task_package(tmp_path):
    """核心链路：拷贝字节一致、副本归属目标单位且 type=task、manifest 带溯源。"""
    pkg = _source_package(tmp_path)
    db = _FakeDB(first_item=pkg)
    svc = _make_service(tmp_path, db)

    result = svc.distribute_package(
        package_id=7,
        operator_id=1,
        operator_name="admin",
        note="请下级核对入库",
        allowed_org_ids={10, 20},
    )

    copy_path = tmp_path / "uploads" / result["file_name"]
    assert copy_path.exists()
    assert copy_path.read_bytes() == Path(pkg.file_path).read_bytes()
    assert result["reused"] is False
    assert result["org_id"] == 20
    assert result["org_code"] == "C001"
    assert result["org_name"] == "下级单位"
    assert result["source_package_id"] == 7
    assert result["source_package_code"] == "IMP-7"
    assert result["data_types"] == ["villages"]
    assert result["download_url"] == "/api/v1/data-packages/555/download"
    assert result["checksum"] == pkg.checksum

    assert db.commits == 1 and len(db.added) == 1
    copy = db.added[0]
    assert copy.org_id == 20
    assert copy.type == "task"
    assert copy.status == "validated"
    assert copy.checksum == pkg.checksum
    assert copy.record_count == 3
    assert copy.created_by == 1
    assert copy.package_code.startswith("DIST-C001-")
    dist = copy.manifest["distribution"]
    assert dist["from_package_id"] == 7
    # F9：副本库内 manifest 类型与记录 type=task 对齐（zip 包体保持原样）
    assert copy.manifest["package_type"] == "task"
    assert dist["from_package_code"] == "IMP-7"
    assert dist["from_org_id"] == 10
    assert dist["target_org_id"] == 20
    assert dist["target_org_code"] == "C001"
    assert dist["note"] == "请下级核对入库"
    assert dist["distributed_by"] == 1 and dist["distributed_by_name"] == "admin"
    assert dist["distributed_at"]
    # 原包 manifest 不得被改写（只写副本）
    assert "distribution" not in pkg.manifest


def test_distribute_explicit_target_org_success(tmp_path):
    """显式指定 target_org_id：无需 manifest.org_code，按给定单位下发。"""
    pkg = _source_package(tmp_path, manifest={})
    db = _FakeDB(first_item=pkg)
    svc = _make_service(tmp_path, db, _OrgService(by_id=TARGET))

    result = svc.distribute_package(package_id=7, operator_id=1, target_org_id=20)
    assert result["org_id"] == 20
    assert result["reused"] is False
    assert db.added[0].org_id == 20


def test_distribute_non_list_data_types_fallback_to_empty(tmp_path):
    """源包 data_types 非列表（旧脏数据）→ 副本回退空列表，其余字段有默认兜底。"""
    pkg = _source_package(tmp_path, data_types=None, record_count=0, version=None)
    db = _FakeDB(first_item=pkg)
    svc = _make_service(tmp_path, db)

    result = svc.distribute_package(package_id=7, operator_id=1)
    copy = db.added[0]
    assert copy.data_types == [] and result["data_types"] == []
    assert copy.record_count == 0
    assert copy.version == "1.0"


# ── 服务层：幂等复用 ────────────────────────────────────────────────────


def test_distribute_reuses_existing_copy_ignoring_other_tasks(tmp_path):
    """幂等：同一来源包已下发且副本文件仍在 → 直接复用既有副本，不重复拷贝。"""
    pkg = _source_package(tmp_path)
    existing_file = tmp_path / "existing.zip"
    existing_file.write_bytes(b"old-copy")
    matching = SimpleNamespace(
        id=88,
        package_code="DIST-OLD",
        org_id=20,
        type="task",
        file_path=str(existing_file),
        file_name="DIST-OLD.zip",
        file_size=8,
        checksum="sha256:x",
        record_count=3,
        data_types=["villages"],
        manifest={"distribution": {"from_package_id": 7}},
    )
    # 干扰项：manifest 非字典 / 来源包 id 不匹配 → 均须跳过
    no_manifest = SimpleNamespace(
        id=89, manifest=None, file_path=None, file_name=None,
        file_size=0, checksum=None, record_count=0, data_types=None,
    )
    other_source = SimpleNamespace(
        id=90, manifest={"distribution": {"from_package_id": 999}},
        file_path=None, file_name=None, file_size=0, checksum=None,
        record_count=0, data_types=None,
    )
    db = _FakeDB(first_item=pkg, all_items=[no_manifest, other_source, matching])
    svc = _make_service(tmp_path, db)

    result = svc.distribute_package(package_id=7, operator_id=1, allowed_org_ids={20})

    assert result["reused"] is True
    assert result["package_id"] == 88
    assert result["download_url"] == "/api/v1/data-packages/88/download"
    assert result["data_types"] == ["villages"]
    assert db.added == [] and db.commits == 0


def test_distribute_matching_copy_missing_file_creates_new(tmp_path):
    """旧副本文件已被清理 → 不复用，重新拷贝生成新副本。"""
    pkg = _source_package(tmp_path)
    stale = SimpleNamespace(
        id=88, package_code="DIST-OLD", org_id=20, type="task",
        manifest={"distribution": {"from_package_id": 7}},
        file_path=str(tmp_path / "gone.zip"),
        file_name="gone.zip", file_size=1, checksum="sha256:x",
        record_count=3, data_types=["villages"],
    )
    db = _FakeDB(first_item=pkg, all_items=[stale])
    svc = _make_service(tmp_path, db)

    result = svc.distribute_package(package_id=7, operator_id=1)
    assert result["reused"] is False
    assert result["package_id"] == 555
    assert len(db.added) == 1 and db.commits == 1


# ── 服务层：异常路径 ────────────────────────────────────────────────────


def test_missing_package_raises_404(tmp_path):
    db = _FakeDB(first_item=None)
    with pytest.raises(BusinessError) as exc:
        _make_service(tmp_path, db).distribute_package(package_id=1234, operator_id=1)
    assert exc.value.status_code == 404
    assert "数据包不存在" in exc.value.message


def test_rejects_not_imported(tmp_path):
    """未恢复（未导入完成）的包不得下发 —— 必须 409 而非静默生成副本。"""
    pkg = _source_package(tmp_path, status="validated")
    db = _FakeDB(first_item=pkg)
    with pytest.raises(BusinessError) as exc:
        _make_service(tmp_path, db).distribute_package(package_id=7, operator_id=1)
    assert exc.value.status_code == 409
    assert "仅已恢复" in exc.value.message
    assert db.added == []


def test_forbidden_target_org(tmp_path):
    """目标单位不在调用者可达组织集合内 → 403，不落副本。"""
    pkg = _source_package(tmp_path)
    db = _FakeDB(first_item=pkg)
    with pytest.raises(BusinessError) as exc:
        _make_service(tmp_path, db).distribute_package(
            package_id=7, operator_id=1, allowed_org_ids={999}
        )
    assert exc.value.status_code == 403
    assert "无权" in exc.value.message
    assert db.added == []


def test_explicit_target_org_not_found_404(tmp_path):
    pkg = _source_package(tmp_path)
    orgs = _OrgService(by_id=None, by_code=TARGET)
    with pytest.raises(BusinessError) as exc:
        _make_service(tmp_path, _FakeDB(first_item=pkg), orgs).distribute_package(
            package_id=7, operator_id=1, target_org_id=77
        )
    assert exc.value.status_code == 404
    assert "目标单位不存在" in exc.value.message


def test_missing_manifest_org_code_400(tmp_path):
    pkg = _source_package(tmp_path, manifest={})
    with pytest.raises(BusinessError) as exc:
        _make_service(tmp_path, _FakeDB(first_item=pkg)).distribute_package(
            package_id=7, operator_id=1
        )
    assert exc.value.status_code == 400
    assert "缺少来源单位编号" in exc.value.message


def test_manifest_none_treated_as_missing_org_code(tmp_path):
    """manifest 列为空（历史脏数据）→ 按缺少来源单位编号处理，不崩。"""
    pkg = _source_package(tmp_path, manifest=None)
    with pytest.raises(BusinessError) as exc:
        _make_service(tmp_path, _FakeDB(first_item=pkg)).distribute_package(
            package_id=7, operator_id=1
        )
    assert exc.value.status_code == 400


def test_unknown_org_code_400(tmp_path):
    pkg = _source_package(tmp_path)
    orgs = _OrgService(by_code=None)
    with pytest.raises(BusinessError) as exc:
        _make_service(tmp_path, _FakeDB(first_item=pkg), orgs).distribute_package(
            package_id=7, operator_id=1
        )
    assert exc.value.status_code == 400
    assert "C001" in exc.value.message


def test_source_file_missing_409(tmp_path):
    pkg = _source_package(tmp_path, file_path=str(tmp_path / "gone.zip"))
    db = _FakeDB(first_item=pkg)
    with pytest.raises(BusinessError) as exc:
        _make_service(tmp_path, db).distribute_package(package_id=7, operator_id=1)
    assert exc.value.status_code == 409
    assert "原始文件不存在" in exc.value.message
    assert db.added == []


def test_checksum_mismatch_aborts_and_cleans(tmp_path):
    """拷贝后校验和不一致（源文件损坏）→ 409 且不留半成品副本。"""
    pkg = _source_package(tmp_path, checksum="sha256:" + "0" * 64)
    db = _FakeDB(first_item=pkg)
    svc = _make_service(tmp_path, db)
    with pytest.raises(BusinessError) as exc:
        svc.distribute_package(package_id=7, operator_id=1)
    assert exc.value.status_code == 409
    assert "校验和" in exc.value.message
    assert list((tmp_path / "uploads").glob("*.zip")) == []
    assert db.added == []


def test_copy_failure_500_and_no_leftover(tmp_path, monkeypatch):
    """磁盘/权限失败 → 500 明确文案，且不落库、不留半成品。"""
    pkg = _source_package(tmp_path)
    db = _FakeDB(first_item=pkg)
    svc = _make_service(tmp_path, db)

    def _boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(svc_mod.shutil, "copy2", _boom)
    with pytest.raises(BusinessError) as exc:
        svc.distribute_package(package_id=7, operator_id=1)
    assert exc.value.status_code == 500
    assert "拷贝数据包文件失败" in exc.value.message
    assert list((tmp_path / "uploads").glob("*.zip")) == []
    assert db.added == []


def test_discard_failure_does_not_mask_original_error(tmp_path, monkeypatch):
    """清理半成品失败（文件被占用）只留痕，不能掩盖/改写原始 409 语义。"""
    pkg = _source_package(tmp_path, checksum="sha256:" + "0" * 64)
    svc = _make_service(tmp_path, _FakeDB(first_item=pkg))

    def _remove_boom(path):
        raise OSError("file locked")

    monkeypatch.setattr(svc_mod.os, "remove", _remove_boom)
    with pytest.raises(BusinessError) as exc:
        svc.distribute_package(package_id=7, operator_id=1)
    assert exc.value.status_code == 409


# ── API 端点 ────────────────────────────────────────────────────────────


@pytest.fixture
def api_env():
    """组装 TestClient 与依赖替身（与既有 data_packages API 测试同口径）。"""
    from app.api.v1.data.data import data_packages as api_mod
    from app.api.v1.data.data.data_packages import (
        get_permission_service,
    )
    from app.core.database import get_db
    from app.core.security import get_current_user
    from app.main import app

    admin = SimpleNamespace(
        id=1, username="admin", role="admin", is_superuser=True, organization_id=10
    )
    mock_db = MagicMock()
    perm = MagicMock()
    perm.can_access_organization.return_value = True
    perm.get_accessible_organizations.return_value = [10, 20]

    app.dependency_overrides[get_current_user] = lambda: admin
    app.dependency_overrides[get_db] = lambda: mock_db
    app.dependency_overrides[get_permission_service] = lambda: perm
    tc = TestClient(app, raise_server_exceptions=False)
    try:
        yield tc, app, api_mod
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_permission_service, None)


def _distribute_result_payload():
    return {
        "package_id": 555,
        "package_code": "DIST-C001-20261218-abc",
        "org_id": 20,
        "org_code": "C001",
        "org_name": "下级单位",
        "file_name": "DIST-C001-20261218-abc.zip",
        "file_size": 28,
        "checksum": "sha256:abc",
        "record_count": 3,
        "data_types": ["villages"],
        "source_package_id": 7,
        "source_package_code": "IMP-7",
        "reused": False,
        "download_url": "/api/v1/data-packages/555/download",
    }


def test_endpoint_distribute_success_and_audit(api_env, monkeypatch):
    from app.api.v1.data.data.data_packages import get_package_service

    tc, app, api_mod = api_env
    audit = []
    monkeypatch.setattr(api_mod, "_safe_write_work_log", lambda *a, **k: audit.append((a, k)))
    svc = MagicMock()
    svc.get_package.return_value = SimpleNamespace(id=7, org_id=10, package_code="IMP-7")
    svc.distribute_package.return_value = _distribute_result_payload()
    app.dependency_overrides[get_package_service] = lambda: svc
    try:
        resp = tc.post("/api/v1/data-packages/7/distribute", json={"note": "请查收"})
    finally:
        app.dependency_overrides.pop(get_package_service, None)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["data"]["package_id"] == 555
    assert body["data"]["org_code"] == "C001"
    assert body["data"]["reused"] is False
    assert "下发副本" in body["message"]
    svc.distribute_package.assert_called_once()
    kwargs = svc.distribute_package.call_args.kwargs
    assert kwargs["package_id"] == 7
    assert kwargs["operator_id"] == 1
    assert kwargs["operator_name"] == "admin"
    assert kwargs["note"] == "请查收"
    assert kwargs["allowed_org_ids"] == {10, 20}
    # 审计留痕：动作 distribute + 副本编号（_safe_write_work_log 第 4 个实参为 entity_name）
    assert audit and audit[0][0][1] == "distribute"
    assert audit[0][0][3] == "DIST-C001-20261218-abc"
    assert "IMP-7" in audit[0][1]["detail"]


def test_endpoint_distribute_without_body(api_env):
    """请求体缺省（不传 JSON）也能下发（target/note 均可选）。"""
    from app.api.v1.data.data.data_packages import get_package_service

    tc, app, _ = api_env
    svc = MagicMock()
    svc.get_package.return_value = SimpleNamespace(id=7, org_id=10, package_code="IMP-7")
    svc.distribute_package.return_value = _distribute_result_payload()
    app.dependency_overrides[get_package_service] = lambda: svc
    try:
        resp = tc.post("/api/v1/data-packages/7/distribute")
    finally:
        app.dependency_overrides.pop(get_package_service, None)

    assert resp.status_code == 200, resp.text
    kwargs = svc.distribute_package.call_args.kwargs
    assert kwargs["target_org_id"] is None and kwargs["note"] is None


def test_endpoint_distribute_package_not_found_404(api_env):
    from app.api.v1.data.data.data_packages import get_package_service

    tc, app, _ = api_env
    svc = MagicMock()
    svc.get_package.return_value = None
    app.dependency_overrides[get_package_service] = lambda: svc
    try:
        resp = tc.post("/api/v1/data-packages/99999/distribute")
    finally:
        app.dependency_overrides.pop(get_package_service, None)
    assert resp.status_code == 404


def test_endpoint_distribute_org_forbidden_404(api_env):
    from app.api.v1.data.data.data_packages import (
        get_package_service,
        get_permission_service,
    )
    from app.main import app as _app

    tc, app, _ = api_env
    perm = MagicMock()
    perm.can_access_organization.return_value = False
    svc = MagicMock()
    svc.get_package.return_value = SimpleNamespace(id=7, org_id=99, package_code="IMP-7")
    app.dependency_overrides[get_package_service] = lambda: svc
    app.dependency_overrides[get_permission_service] = lambda: perm
    try:
        resp = tc.post("/api/v1/data-packages/7/distribute")
    finally:
        app.dependency_overrides.pop(get_package_service, None)
        app.dependency_overrides.pop(get_permission_service, None)
    assert resp.status_code == 404
    svc.distribute_package.assert_not_called()
    assert _app is app


def test_endpoint_distribute_business_error_status_passthrough(api_env):
    """服务层 409（未恢复/校验失败等）必须原样透传状态码与文案。"""
    from app.api.v1.data.data.data_packages import get_package_service

    tc, app, _ = api_env
    svc = MagicMock()
    svc.get_package.return_value = SimpleNamespace(id=7, org_id=10, package_code="IMP-7")
    svc.distribute_package.side_effect = BusinessError(
        "仅已恢复（导入完成）的数据包可下发；当前状态: validated", status_code=409
    )
    app.dependency_overrides[get_package_service] = lambda: svc
    try:
        resp = tc.post("/api/v1/data-packages/7/distribute")
    finally:
        app.dependency_overrides.pop(get_package_service, None)
    assert resp.status_code == 409
    assert "仅已恢复" in resp.text


def test_endpoint_distribute_non_admin_403(api_env):
    from app.api.v1.data.data.data_packages import get_package_service
    from app.core.security import get_current_user

    tc, app, _ = api_env
    viewer = SimpleNamespace(
        id=2, username="viewer", role="viewer", is_superuser=False, organization_id=10
    )
    svc = MagicMock()
    app.dependency_overrides[get_current_user] = lambda: viewer
    app.dependency_overrides[get_package_service] = lambda: svc
    try:
        resp = tc.post("/api/v1/data-packages/7/distribute")
    finally:
        app.dependency_overrides.pop(get_package_service, None)
    assert resp.status_code == 403
    svc.distribute_package.assert_not_called()
