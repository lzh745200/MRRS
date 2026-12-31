# -*- coding: utf-8 -*-
"""P1：上报包中心/基层端点测试（导入、校验、提交、撤回、导出、回执确认）。"""
from __future__ import annotations

import io
import uuid
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from fastapi import HTTPException, UploadFile
from sqlalchemy.orm import sessionmaker

from app.api.v1.center import (
    _report_package_http_error as center_http_error,
    commit_center_report_package,
    import_report_package,
    list_center_report_packages,
    revoke_center_report_package,
    validate_center_report_package,
)
from app.api.v1.unit import (
    UnitPackageExportRequest,
    _report_package_http_error as unit_http_error,
    export_my_unit_package,
    list_my_unit_packages,
)
from app.models.report_package import ReportPackage, ReportReceipt
from app.models.unit import Unit, UnitGrant
from app.models.unit_package_key import UnitPackageKey
from app.services import report_package_service as rps
from app.services import unit_key_service
from app.services.report_package_service import ReportPackageError
from app.utils.audit_logger import AuditAction


@pytest.fixture()
def session(tmp_path):
    engine = sa.create_engine(f"sqlite:///{(tmp_path / 'rp_api.db').as_posix()}")
    Unit.__table__.create(engine)
    UnitGrant.__table__.create(engine)
    UnitPackageKey.__table__.create(engine)
    ReportPackage.__table__.create(engine)
    ReportReceipt.__table__.create(engine)
    db = sessionmaker(bind=engine)()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


@pytest.fixture(autouse=True)
def fake_secrets(monkeypatch):
    store: dict[str, str] = {}

    def _set(key, value):
        store[key] = value

    def _get(key):
        return store.get(key, "")

    monkeypatch.setattr(unit_key_service.runtime_secrets, "set_secret", _set)
    monkeypatch.setattr(unit_key_service.runtime_secrets, "get_secret", _get)
    return store


@pytest.fixture(autouse=True)
def export_dir(tmp_path, monkeypatch):
    root = tmp_path / "exports"
    monkeypatch.setattr(rps, "get_runtime_exports_path", lambda sub="": root / sub)
    return root


@pytest.fixture()
def units(session):
    center_row = Unit(unit_code="000000", name="汇总中心", unit_type="center")
    session.add(center_row)
    session.flush()
    g1 = Unit(unit_code="100001", name="甲乡", unit_type="grassroots", parent_id=center_row.id)
    g2 = Unit(unit_code="100002", name="乙乡", unit_type="grassroots", parent_id=center_row.id)
    g3 = Unit(unit_code="100003", name="停用乡", unit_type="grassroots", parent_id=center_row.id)
    g3.status = "inactive"
    session.add_all([g1, g2, g3])
    session.commit()
    session.add_all(
        [
            UnitGrant(unit_id=g1.id, form_code="form_a", grant_level="edit"),
            UnitGrant(unit_id=g1.id, form_code="form_b", grant_level="edit"),
            UnitGrant(unit_id=g1.id, form_code="form_view", grant_level="view"),
            UnitGrant(unit_id=g2.id, form_code="form_a", grant_level="edit"),
        ]
    )
    session.commit()
    return SimpleNamespace(center=center_row, g1=g1, g2=g2, g3=g3)


@pytest.fixture()
def center_audit():
    with patch("app.api.v1.center.log_audit") as mock:
        yield mock


@pytest.fixture()
def unit_audit():
    with patch("app.api.v1.unit.log_audit") as mock:
        yield mock


def _center_user():
    return SimpleNamespace(id=1, username="center", principal_type="center_admin")


def _unit_user(unit_id, principal_type="unit_admin"):
    return SimpleNamespace(
        id=2, username="u1", principal_type=principal_type, unit_id=unit_id
    )


def _legacy_user():
    return SimpleNamespace(id=3, username="admin", role="admin", is_superuser=True)


def _key(session, unit_id):
    return unit_key_service.generate_key(session, unit_id)


def _raw(session, unit_id, *, period="2026-12", seq=1, form_data=None, base_package_id=None):
    pkg = rps.export_unit_package(
        session,
        unit_id=unit_id,
        period=period,
        seq=seq,
        form_data={"form_a": [{"n": 1}]} if form_data is None else form_data,
        base_package_id=base_package_id,
        app_version="1.0.0",
    )
    raw = Path(pkg.file_path).read_bytes()
    session.delete(pkg)
    session.commit()
    return raw


def _upload(raw: bytes) -> UploadFile:
    return UploadFile(file=io.BytesIO(raw), filename="report.mrpack")


def _tamper_zip(raw: bytes) -> bytes:
    members: dict[str, bytes] = {}
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        for name in zf.namelist():
            members[name] = zf.read(name)
    members["README.txt"] = b"tampered"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content in members.items():
            zf.writestr(name, content)
    return buf.getvalue()


class TestErrorMapping:
    @pytest.mark.parametrize(
        "code,status",
        [
            (rps.CODE_NOT_FOUND, 404),
            (rps.CODE_CONFLICT, 409),
            (rps.CODE_TAMPER, 409),
            (rps.CODE_STATE, 409),
            (rps.CODE_FORBIDDEN, 403),
            (rps.CODE_KEY, 409),
            (rps.CODE_INVALID, 400),
            ("unknown_code", 400),
        ],
    )
    def test_center_and_unit_http_error_mapping(self, code, status):
        exc = ReportPackageError("故障", code)
        assert center_http_error(exc).status_code == status
        assert center_http_error(exc).detail == "故障"
        assert unit_http_error(exc).status_code == status
        assert unit_http_error(exc).detail == "故障"


class TestCenterReportPackages:
    @pytest.mark.asyncio
    async def test_list_filters_and_principal_guard(self, session, units, center_audit):
        _key(session, units.g1.id)
        _key(session, units.g2.id)
        p1 = rps.export_unit_package(
            session,
            unit_id=units.g1.id,
            period="2026-11",
            seq=1,
            form_data={"form_a": []},
            app_version="1.0.0",
        )
        p2 = rps.export_unit_package(
            session,
            unit_id=units.g2.id,
            period="2026-12",
            seq=1,
            form_data={"form_a": []},
            app_version="1.0.0",
        )
        resp = await list_center_report_packages(
            status=None,
            unit_code=None,
            period=None,
            current_user=_center_user(),
            db=session,
        )
        assert resp["data"]["total"] == 2
        filtered = await list_center_report_packages(
            status="received",
            unit_code="100001",
            period="2026-11",
            current_user=_center_user(),
            db=session,
        )
        assert [item["package_id"] for item in filtered["data"]["items"]] == [p1.package_id]
        assert p2.package_id not in {item["package_id"] for item in filtered["data"]["items"]}

        with pytest.raises(HTTPException) as ei:
            await list_center_report_packages(
                status=None, unit_code=None, period=None,
                current_user=_legacy_user(), db=session,
            )
        assert ei.value.status_code == 403

    @pytest.mark.asyncio
    async def test_import_success_idempotent_and_audit(self, session, units, center_audit):
        _key(session, units.g1.id)
        raw = _raw(session, units.g1.id)
        resp = await import_report_package(
            file=_upload(raw), current_user=_center_user(), db=session
        )
        assert resp["data"]["already_imported"] is False
        assert resp["data"]["package"]["status"] == "received"
        assert resp["message"] == "上报包已接收"
        center_audit.assert_called_once()
        assert center_audit.call_args.args[0] == AuditAction.REPORT_PACKAGE_IMPORT

        again = await import_report_package(
            file=_upload(raw), current_user=_center_user(), db=session
        )
        assert again["data"]["already_imported"] is True
        assert again["message"] == "已存在相同上报包（幂等）"
        assert session.query(ReportPackage).count() == 1
        assert center_audit.call_count == 2

    @pytest.mark.asyncio
    async def test_import_tamper_and_invalid_audited(self, session, units, center_audit):
        _key(session, units.g1.id)
        raw = _raw(session, units.g1.id)
        await import_report_package(file=_upload(raw), current_user=_center_user(), db=session)
        center_audit.reset_mock()

        with pytest.raises(HTTPException) as ei:
            await import_report_package(
                file=_upload(_tamper_zip(raw)), current_user=_center_user(), db=session
            )
        assert ei.value.status_code == 409
        center_audit.assert_called_once()
        assert center_audit.call_args.args[0] == AuditAction.PACKAGE_TAMPER

        center_audit.reset_mock()
        with pytest.raises(HTTPException) as ei2:
            await import_report_package(
                file=_upload(b"not a zip"), current_user=_center_user(), db=session
            )
        assert ei2.value.status_code == 400
        center_audit.assert_called_once()
        assert center_audit.call_args.args[0] == AuditAction.REPORT_PACKAGE_REJECTED

    @pytest.mark.asyncio
    async def test_import_oversize_and_principal_guard(
        self, session, units, center_audit, monkeypatch
    ):
        monkeypatch.setattr(rps, "MAX_PACKAGE_BYTES", 4)
        with pytest.raises(HTTPException) as ei:
            await import_report_package(
                file=_upload(b"12345"), current_user=_center_user(), db=session
            )
        assert ei.value.status_code == 413
        assert ei.value.detail == "上报包过大"
        center_audit.assert_not_called()

        monkeypatch.setattr(rps, "MAX_PACKAGE_BYTES", 128 * 1024 * 1024)
        with pytest.raises(HTTPException) as ei2:
            await import_report_package(
                file=_upload(b"data"), current_user=_legacy_user(), db=session
            )
        assert ei2.value.status_code == 403

    @pytest.mark.asyncio
    async def test_validate_success_not_found_and_failure_audit(
        self, session, units, center_audit
    ):
        _key(session, units.g1.id)
        raw = _raw(session, units.g1.id)
        imported = await import_report_package(
            file=_upload(raw), current_user=_center_user(), db=session
        )
        package_id = imported["data"]["package"]["package_id"]
        center_audit.reset_mock()

        resp = await validate_center_report_package(
            package_id, current_user=_center_user(), db=session
        )
        assert resp["data"]["status"] == "validated"
        center_audit.assert_called_once()
        assert center_audit.call_args.args[0] == AuditAction.REPORT_PACKAGE_VALIDATE

        center_audit.reset_mock()
        with pytest.raises(HTTPException) as ei:
            await validate_center_report_package(
                "missing-package", current_user=_center_user(), db=session
            )
        assert ei.value.status_code == 404
        center_audit.assert_not_called()

        raw2 = _raw(session, units.g1.id, seq=2)
        imported2 = await import_report_package(
            file=_upload(raw2), current_user=_center_user(), db=session
        )
        pkg2_id = imported2["data"]["package"]["package_id"]
        from app.models.report_package import ReportPackage as _RP

        stored_path = Path(session.query(_RP).filter_by(package_id=pkg2_id).one().file_path)
        stored_path.unlink()
        center_audit.reset_mock()
        with pytest.raises(HTTPException) as ei2:
            await validate_center_report_package(
                pkg2_id, current_user=_center_user(), db=session
            )
        assert ei2.value.status_code == 409
        center_audit.assert_called_once()
        assert center_audit.call_args.args[0] == AuditAction.REPORT_PACKAGE_REJECTED
        rejected = session.query(ReportPackage).filter_by(package_id=pkg2_id).one()
        assert rejected.status == "rejected"

    @pytest.mark.asyncio
    async def test_commit_success_error_and_late_archive(self, session, units, center_audit):
        _key(session, units.g1.id)
        raw1 = _raw(session, units.g1.id, seq=1)
        raw2 = _raw(session, units.g1.id, seq=2)
        imp1 = await import_report_package(
            file=_upload(raw1), current_user=_center_user(), db=session
        )
        imp2 = await import_report_package(
            file=_upload(raw2), current_user=_center_user(), db=session
        )
        id1 = imp1["data"]["package"]["package_id"]
        id2 = imp2["data"]["package"]["package_id"]

        with pytest.raises(HTTPException) as ei:
            await commit_center_report_package(id1, current_user=_center_user(), db=session)
        assert ei.value.status_code == 409

        await validate_center_report_package(id1, current_user=_center_user(), db=session)
        await validate_center_report_package(id2, current_user=_center_user(), db=session)
        resp2 = await commit_center_report_package(id2, current_user=_center_user(), db=session)
        assert resp2["data"]["status"] == "committed"
        assert resp2["message"] == "上报包已提交"

        center_audit.reset_mock()
        resp1 = await commit_center_report_package(id1, current_user=_center_user(), db=session)
        assert resp1["data"]["status"] == "archived"
        assert resp1["message"] == "迟到旧序号上报包已归档"
        center_audit.assert_called_once()
        assert center_audit.call_args.args[0] == AuditAction.REPORT_PACKAGE_COMMIT

    @pytest.mark.asyncio
    async def test_revoke_confirm_guard_success_and_not_found(
        self, session, units, center_audit
    ):
        _key(session, units.g1.id)
        raw = _raw(session, units.g1.id)
        imp = await import_report_package(
            file=_upload(raw), current_user=_center_user(), db=session
        )
        pid = imp["data"]["package"]["package_id"]
        await validate_center_report_package(pid, current_user=_center_user(), db=session)
        await commit_center_report_package(pid, current_user=_center_user(), db=session)

        with pytest.raises(HTTPException) as ei:
            await revoke_center_report_package(
                pid, confirm=False, current_user=_center_user(), db=session
            )
        assert ei.value.status_code == 400
        row = session.query(ReportPackage).filter_by(package_id=pid).one()
        assert row.status == "committed"

        center_audit.reset_mock()
        resp = await revoke_center_report_package(
            pid, confirm=True, current_user=_center_user(), db=session
        )
        assert resp["data"]["status"] == "revoked"
        assert resp["message"] == "上报包已撤回并恢复上一版本"
        center_audit.assert_called_once()
        assert center_audit.call_args.args[0] == AuditAction.REPORT_PACKAGE_REVOKE

        with pytest.raises(HTTPException) as ei2:
            await revoke_center_report_package(
                "missing", confirm=True, current_user=_center_user(), db=session
            )
        assert ei2.value.status_code == 404


class TestUnitReportPackages:
    @pytest.mark.asyncio
    async def test_list_own_packages_filters_and_guard(self, session, units, unit_audit):
        _key(session, units.g1.id)
        _key(session, units.g2.id)
        p1 = rps.export_unit_package(
            session,
            unit_id=units.g1.id,
            period="2026-11",
            seq=1,
            form_data={"form_a": []},
            app_version="1.0.0",
        )
        p2 = rps.export_unit_package(
            session,
            unit_id=units.g1.id,
            period="2026-12",
            seq=1,
            form_data={"form_a": []},
            app_version="1.0.0",
        )
        other = rps.export_unit_package(
            session,
            unit_id=units.g2.id,
            period="2026-12",
            seq=1,
            form_data={"form_a": []},
            app_version="1.0.0",
        )
        resp = await list_my_unit_packages(
            status=None, period=None, current_user=_unit_user(units.g1.id), db=session
        )
        ids = {item["package_id"] for item in resp["data"]["items"]}
        assert ids == {p1.package_id, p2.package_id}
        assert other.package_id not in ids
        assert resp["data"]["total"] == 2

        filtered = await list_my_unit_packages(
            status="received",
            period="2026-12",
            current_user=_unit_user(units.g1.id, principal_type="filler"),
            db=session,
        )
        assert [item["package_id"] for item in filtered["data"]["items"]] == [p2.package_id]

        with pytest.raises(HTTPException) as ei:
            await list_my_unit_packages(
                status=None, period=None, current_user=_center_user(), db=session
            )
        assert ei.value.status_code == 403
        with pytest.raises(HTTPException) as ei2:
            await list_my_unit_packages(
                status=None, period=None, current_user=_unit_user(None), db=session
            )
        assert ei2.value.status_code == 403

    @pytest.mark.asyncio
    async def test_export_success_and_audit(self, session, units, unit_audit):
        _key(session, units.g1.id)
        payload = UnitPackageExportRequest(
            period="2026-12", seq=1, form_data={"form_a": [{"n": 1}]}
        )
        resp = await export_my_unit_package(
            payload, current_user=_unit_user(units.g1.id), db=session
        )
        data = resp["data"]
        assert data["package"]["status"] == "received"
        assert data["package"]["unit_code"] == "100001"
        assert data["file_name"].endswith(".mrpack")
        # to_dict 不暴露服务端绝对路径，只给文件名
        assert "file_path" not in data["package"]
        assert data["package"]["file_name"] == data["file_name"]
        unit_audit.assert_called_once()
        assert unit_audit.call_args.args[0] == AuditAction.REPORT_PACKAGE_EXPORT

    @pytest.mark.asyncio
    async def test_export_permission_and_service_errors(self, session, units, unit_audit):
        payload = UnitPackageExportRequest(
            period="2026-12", seq=1, form_data={"form_a": []}
        )
        # filler / 中心 / 未绑定单位均 403
        with pytest.raises(HTTPException) as ei:
            await export_my_unit_package(
                payload,
                current_user=_unit_user(units.g1.id, principal_type="filler"),
                db=session,
            )
        assert ei.value.status_code == 403
        with pytest.raises(HTTPException) as ei2:
            await export_my_unit_package(payload, current_user=_center_user(), db=session)
        assert ei2.value.status_code == 403
        with pytest.raises(HTTPException) as ei3:
            await export_my_unit_package(
                payload, current_user=_unit_user(None), db=session
            )
        assert ei3.value.status_code == 403

        # 无签名密钥 → CODE_KEY → 409
        with pytest.raises(HTTPException) as ei4:
            await export_my_unit_package(
                payload, current_user=_unit_user(units.g1.id), db=session
            )
        assert ei4.value.status_code == 409

        _key(session, units.g1.id)
        bad_period = UnitPackageExportRequest(
            period="bad-period", seq=1, form_data={"form_a": []}
        )
        with pytest.raises(HTTPException) as ei5:
            await export_my_unit_package(
                bad_period, current_user=_unit_user(units.g1.id), db=session
            )
        assert ei5.value.status_code == 400
        view_only = UnitPackageExportRequest(
            period="2026-12", seq=1, form_data={"form_view": []}
        )
        with pytest.raises(HTTPException) as ei6:
            await export_my_unit_package(
                view_only, current_user=_unit_user(units.g1.id), db=session
            )
        assert ei6.value.status_code == 403
        unit_audit.assert_not_called()
