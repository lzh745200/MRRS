# -*- coding: utf-8 -*-
"""P1 回执包（.rcpt）闭环测试：中心签发/下载、基层验签导入、信任登记与异常分支。"""
from __future__ import annotations

import hashlib
import io
import json
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import sqlalchemy as sa
from fastapi import HTTPException, UploadFile
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from app.api.v1.center import (
    CenterKeyValidDaysRequest,
    create_center_key,
    download_center_report_receipt,
    export_center_report_receipt,
    list_center_keys,
    rotate_center_key,
)
from app.api.v1.unit import (
    import_my_unit_receipt,
    list_my_unit_receipts,
)
from app.models.report_package import ReportPackage, ReportReceipt
from app.models.unit import Unit, UnitGrant
from app.models.unit_package_key import UnitPackageKey
from app.services import report_package_service as svc
from app.services import unit_key_service
from app.services.unit_key_service import UnitKeyError

CODE_INVALID = svc.CODE_INVALID
CODE_TAMPER = svc.CODE_TAMPER
CODE_CONFLICT = svc.CODE_CONFLICT
CODE_FORBIDDEN = svc.CODE_FORBIDDEN
CODE_NOT_FOUND = svc.CODE_NOT_FOUND
CODE_STATE = svc.CODE_STATE
CODE_KEY = svc.CODE_KEY
CODE_KEY_UNTRUSTED = svc.CODE_KEY_UNTRUSTED


# ── fixtures ────────────────────────────────────────────────────────────────


@pytest.fixture()
def session(tmp_path):
    engine = sa.create_engine(f"sqlite:///{(tmp_path / 'rcpt.db').as_posix()}")
    for model in (Unit, UnitGrant, UnitPackageKey, ReportPackage, ReportReceipt):
        model.__table__.create(engine)
    db = sessionmaker(bind=engine)()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


@pytest.fixture(autouse=True)
def fake_secrets(monkeypatch):
    store: dict[str, str] = {}
    monkeypatch.setattr(
        unit_key_service.runtime_secrets, "set_secret", lambda k, v: store.__setitem__(k, v)
    )
    monkeypatch.setattr(
        unit_key_service.runtime_secrets, "get_secret", lambda k: store.get(k, "")
    )
    return store


@pytest.fixture(autouse=True)
def export_dir(tmp_path, monkeypatch):
    root = tmp_path / "exports"
    monkeypatch.setattr(svc, "get_runtime_exports_path", lambda sub="": root / sub)
    return root


@pytest.fixture(autouse=True)
def config_store(monkeypatch):
    store: dict[str, str] = {}
    monkeypatch.setattr(svc, "get_config", lambda key, default=None: store.get(key, default))
    monkeypatch.setattr(svc, "set_config", lambda key, value, description="": store.__setitem__(key, value))
    return store


@pytest.fixture()
def units(session):
    center = Unit(unit_code="000000", name="汇总中心", unit_type="center")
    g1 = Unit(unit_code="100001", name="甲乡", unit_type="grassroots")
    g2 = Unit(unit_code="100002", name="乙乡", unit_type="grassroots")
    g3 = Unit(unit_code="100003", name="停用乡", unit_type="grassroots")
    g3.status = "inactive"
    session.add_all([center, g1, g2, g3])
    session.commit()
    session.add_all(
        [
            UnitGrant(unit_id=g1.id, form_code="form_a", grant_level="edit"),
            UnitGrant(unit_id=g2.id, form_code="form_a", grant_level="edit"),
        ]
    )
    session.commit()
    return SimpleNamespace(center=center, g1=g1, g2=g2, g3=g3)


def _assert_error(fn, code=None, part=None):
    with pytest.raises(svc.ReportPackageError) as ei:
        fn()
    if code is not None:
        assert ei.value.code == code
    if part is not None:
        assert part in str(ei.value)
    return ei.value


def _zip(members: dict[str, bytes], *, duplicate: str | None = None, directory: str | None = None):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content in members.items():
            zf.writestr(name, content)
        if duplicate is not None:
            zf.writestr(duplicate, b"dup")
        if directory is not None:
            zf.writestr(directory, b"")
    return buf.getvalue()


def _members(raw: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        return {name: zf.read(name) for name in zf.namelist()}


def _merge_raw(raw: bytes, members: dict[str, bytes]) -> bytes:
    return _zip(members)


def _valid_doc() -> dict:
    return {
        "schema_version": "1.0",
        "package_type": "receipt",
        "receipt_id": str(uuid.uuid4()),
        "package_id": str(uuid.uuid4()),
        "package_sha256": "a" * 64,
        "unit_code": "100001",
        "center_code": "000000",
        "period": "2026-12",
        "seq": 1,
        "result": "accepted",
        "message": "ok",
        "issued_at": "2026-12-01T00:00:00+00:00",
        "signer_key_id": "uk_1",
    }


def _ensure_unit_key(session, unit_id):
    if session.query(UnitPackageKey).filter_by(unit_id=unit_id, status="active").first() is None:
        unit_key_service.generate_key(session, unit_id, now=datetime(2026, 1, 1, tzinfo=timezone.utc))


def _committed_package(session, units, *, period="2026-12", seq=1, form_data=None):
    _ensure_unit_key(session, units.g1.id)
    pkg = svc.export_unit_package(
        session,
        unit_id=units.g1.id,
        period=period,
        seq=seq,
        form_data=form_data or {"form_a": [{"n": 1}]},
        app_version="1.0.0",
    )
    svc.validate_package(session, pkg.package_id)
    svc.commit_package(session, pkg.package_id)
    session.refresh(pkg)
    return pkg


def _center_receipt(session, units, *, result="accepted", period="2026-12", seq=1, now=None):
    """构造一个已提交（/撤回）包并由中心签发 .rcpt，返回 (pkg, receipt, raw)。"""
    _ensure_unit_key(session, units.center.id)
    pkg = _committed_package(session, units, period=period, seq=seq)
    if result == "revoked":
        svc.revoke_package(session, pkg.package_id)
    receipt = svc.export_receipt_package(
        session, pkg.package_id, center_unit_id=units.center.id, now=now
    )
    raw = Path(receipt.receipt_file_path).read_bytes()
    return pkg, receipt, raw


def _reset_to_base(session, pkg):
    """模拟形态 B：基层本地仅保留自己导出的包，删除中心侧回执行并复位包状态。"""
    session.query(ReportReceipt).filter_by(package_id=pkg.package_id).delete()
    row = session.query(ReportPackage).filter_by(package_id=pkg.package_id).one()
    row.status = "received"
    session.commit()


# ── 工具/校验 ───────────────────────────────────────────────────────────────


class TestReceiptHelpers:
    def test_trusted_center_keys_config_branches(self, config_store):
        assert svc._load_trusted_center_keys() == {}
        config_store[svc.TRUSTED_CENTER_KEYS_CONFIG_KEY] = "{bad"
        assert svc._load_trusted_center_keys() == {}
        config_store[svc.TRUSTED_CENTER_KEYS_CONFIG_KEY] = "[]"
        assert svc._load_trusted_center_keys() == {}
        config_store[svc.TRUSTED_CENTER_KEYS_CONFIG_KEY] = json.dumps(
            {"c1": {"k1": "fp1", "bad": 1}, "bad": 1, "c2": {"k2": 2}, "c3": {}}
        )
        assert svc._load_trusted_center_keys() == {"c1": {"k1": "fp1"}}
        svc._save_trusted_center_keys({"c1": {"k1": "fp1"}})
        assert json.loads(config_store[svc.TRUSTED_CENTER_KEYS_CONFIG_KEY]) == {
            "c1": {"k1": "fp1"}
        }

    def test_canonical_uuid4(self):
        good = str(uuid.uuid4())
        assert svc._is_canonical_uuid4(good)
        assert not svc._is_canonical_uuid4(123)
        assert not svc._is_canonical_uuid4("not-a-uuid")
        assert not svc._is_canonical_uuid4(str(uuid.uuid1()))
        assert not svc._is_canonical_uuid4(good.upper())

    def test_validate_receipt_doc_valid_and_branches(self):
        doc = _valid_doc()
        assert svc._validate_receipt_doc(doc) is doc
        _assert_error(lambda: svc._validate_receipt_doc([1]), CODE_INVALID, "JSON 对象")
        cases = [
            (lambda d: d.clear(), "schema_version"),
            (lambda d: d.update(schema_version="9"), "schema_version"),
            (lambda d: d.update(package_type="report"), "package_type"),
            (lambda d: d.update(receipt_id="bad"), "receipt_id"),
            (lambda d: d.update(package_id="bad"), "package_id"),
            (lambda d: d.update(package_sha256="xyz"), "package_sha256"),
            (lambda d: d.update(unit_code="12"), "unit_code"),
            (lambda d: d.update(center_code=" "), "center_code"),
            (lambda d: d.update(center_code="c" * 65), "center_code"),
            (lambda d: d.update(center_code=123), "center_code"),
            (lambda d: d.update(period="2026-13"), "period"),
            (lambda d: d.update(seq=True), "seq"),
            (lambda d: d.update(seq=0), "seq"),
            (lambda d: d.update(result="accepted2"), "result"),
            (lambda d: d.update(message=None), "message"),
            (lambda d: d.update(issued_at="2026-12-01T00:00:00"), "issued_at"),
            (lambda d: d.update(issued_at="bad"), "issued_at"),
            (lambda d: d.update(signer_key_id=""), "signer_key_id"),
        ]
        for mutate, part in cases:
            candidate = _valid_doc()
            mutate(candidate)
            _assert_error(lambda c=candidate: svc._validate_receipt_doc(c), CODE_INVALID, part)

    def test_validate_receipt_signature_branches(self):
        doc = _valid_doc()
        good = {"key_id": doc["signer_key_id"], "signature": "aa", "signed_at": doc["issued_at"]}
        svc._validate_receipt_signature(good, doc)
        bad_key = dict(good, key_id="other")
        _assert_error(lambda: svc._validate_receipt_signature(bad_key, doc), CODE_INVALID, "key_id")
        bad_time = dict(good, signed_at="bad")
        _assert_error(lambda: svc._validate_receipt_signature(bad_time, doc), CODE_INVALID, "时间格式")
        diff_time = dict(good, signed_at="2026-12-02T00:00:00+00:00")
        _assert_error(lambda: svc._validate_receipt_signature(diff_time, doc), CODE_INVALID, "不一致")

    def test_read_receipt_zip_errors(self, monkeypatch):
        _assert_error(lambda: svc._read_receipt_zip(b""), CODE_INVALID, "为空")
        _assert_error(lambda: svc._read_receipt_zip("x"), CODE_INVALID, "为空")  # type: ignore[arg-type]
        monkeypatch.setattr(svc, "MAX_RECEIPT_BYTES", 3)
        _assert_error(lambda: svc._read_receipt_zip(b"x" * 4), CODE_INVALID, "超过大小上限")
        monkeypatch.setattr(svc, "MAX_RECEIPT_BYTES", 1024 * 1024)
        _assert_error(lambda: svc._read_receipt_zip(b"not-zip"), CODE_INVALID, "无法读取")

        base = {"receipt.json": b"{}", "checksums.sha256": b"", "signature.ed25519": b"{}"}
        _assert_error(lambda: svc._read_receipt_zip(_zip({})), CODE_INVALID, "缺少 receipt.json")
        _assert_error(
            lambda: svc._read_receipt_zip(_zip({"receipt.json": b"{}"})),
            CODE_INVALID,
            "缺少 checksums.sha256",
        )
        _assert_error(
            lambda: svc._read_receipt_zip(
                _zip({"receipt.json": b"{}", "checksums.sha256": b""})
            ),
            CODE_INVALID,
            "缺少 signature.ed25519",
        )
        _assert_error(
            lambda: svc._read_receipt_zip(_zip(dict(base, **{"evil.txt": b"x"}))),
            CODE_INVALID,
            "未允许",
        )
        _assert_error(
            lambda: svc._read_receipt_zip(_zip(base, duplicate="receipt.json")),
            CODE_INVALID,
            "未允许",
        )
        _assert_error(
            lambda: svc._read_receipt_zip(_zip(base, directory="data/")),
            CODE_INVALID,
            "未允许",
        )
        monkeypatch.setattr(svc, "MAX_RECEIPT_MEMBERS", 1)
        _assert_error(lambda: svc._read_receipt_zip(_zip(base)), CODE_INVALID, "成员数量")
        monkeypatch.setattr(svc, "MAX_RECEIPT_MEMBERS", 16)
        monkeypatch.setattr(svc, "MAX_RECEIPT_UNCOMPRESSED_BYTES", 0)
        _assert_error(lambda: svc._read_receipt_zip(_zip(base)), CODE_INVALID, "解压后大小")
        monkeypatch.setattr(svc, "MAX_RECEIPT_UNCOMPRESSED_BYTES", 1024 * 1024)
        orig_read = svc.read_zip_member
        monkeypatch.setattr(
            svc, "read_zip_member", MagicMock(side_effect=HTTPException(status_code=413))
        )
        _assert_error(lambda: svc._read_receipt_zip(_zip(base)), CODE_INVALID, "解压后大小")
        monkeypatch.setattr(svc, "read_zip_member", orig_read)
        # 无 README 也合法（README 是可选成员）
        assert set(svc._read_receipt_zip(_zip(base))) == set(base)

    def test_read_receipt_zip_encrypted_member(self, monkeypatch):
        class FakeInfo:
            filename = "receipt.json"
            file_size = 1
            flag_bits = 0x1

            def is_dir(self):
                return False

        class FakeZip:
            def __init__(self, *_a, **_k):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def infolist(self):
                return [FakeInfo()]

        monkeypatch.setattr(svc.zipfile, "ZipFile", FakeZip)
        _assert_error(lambda: svc._read_receipt_zip(b"data"), CODE_INVALID, "加密")


class TestReceiptPayload:
    def test_parse_valid_and_payload_error_branches(self, session, units):
        _pkg, _receipt, raw = _center_receipt(session, units)
        parsed = svc.parse_receipt_package(raw)
        assert parsed["receipt"]["result"] == "accepted"
        assert parsed["sha256"] == hashlib.sha256(raw).hexdigest()
        base_members = _members(raw)

        # receipt.json 非法 UTF-8 / 非法 JSON
        bad_utf = dict(base_members, **{"receipt.json": b"\xff\xfe"})
        _assert_error(lambda: svc._parse_receipt_payload(bad_utf), CODE_INVALID, "不是有效 JSON")
        bad_json = dict(base_members, **{"receipt.json": b"{"})
        _assert_error(lambda: svc._parse_receipt_payload(bad_json), CODE_INVALID, "不是有效 JSON")
        # checksums 覆盖集合不符 / 摘要不符
        bad_set = dict(
            base_members,
            **{"checksums.sha256": (hashlib.sha256(b"x").hexdigest() + "  other.txt\n").encode()},
        )
        _assert_error(lambda: svc._parse_receipt_payload(bad_set), CODE_INVALID, "必须仅覆盖")
        bad_sum = dict(base_members, **{"checksums.sha256": ("0" * 64 + "  receipt.json\n").encode()})
        _assert_error(lambda: svc._parse_receipt_payload(bad_sum), CODE_INVALID, "校验失败")
        # signature.ed25519 结构非法
        bad_sig_parse = dict(base_members, **{"signature.ed25519": b"{}"})
        _assert_error(lambda: svc._parse_receipt_payload(bad_sig_parse), CODE_INVALID, "缺少字段")
        # 签名时间与 issued_at 不一致
        sig = json.loads(base_members["signature.ed25519"])
        diff_sig = dict(sig, signed_at="2026-12-02T00:00:00+00:00")
        _assert_error(
            lambda: svc._parse_receipt_payload(
                dict(base_members, **{"signature.ed25519": svc.canonical_json_bytes(diff_sig)})
            ),
            CODE_INVALID,
            "不一致",
        )
        # 公钥缺失 / 非法
        no_pub = {k: v for k, v in sig.items() if k != "public_key"}
        _assert_error(
            lambda: svc._parse_receipt_payload(
                dict(base_members, **{"signature.ed25519": svc.canonical_json_bytes(no_pub)})
            ),
            CODE_INVALID,
            "合法公钥",
        )
        bad_pub = dict(sig, public_key="zz")
        _assert_error(
            lambda: svc._parse_receipt_payload(
                dict(base_members, **{"signature.ed25519": svc.canonical_json_bytes(bad_pub)})
            ),
            CODE_INVALID,
            "合法公钥",
        )
        # 指纹缺失 / 与公钥不符
        no_fp = {k: v for k, v in sig.items() if k != "fingerprint"}
        _assert_error(
            lambda: svc._parse_receipt_payload(
                dict(base_members, **{"signature.ed25519": svc.canonical_json_bytes(no_fp)})
            ),
            CODE_INVALID,
            "公钥指纹",
        )
        bad_fp = dict(sig, fingerprint="WRONG")
        _assert_error(
            lambda: svc._parse_receipt_payload(
                dict(base_members, **{"signature.ed25519": svc.canonical_json_bytes(bad_fp)})
            ),
            CODE_TAMPER,
            "不一致",
        )
        # 签名值错误
        bad_value = dict(sig, signature="00" * 64)
        _assert_error(
            lambda: svc._parse_receipt_payload(
                dict(base_members, **{"signature.ed25519": svc.canonical_json_bytes(bad_value)})
            ),
            CODE_FORBIDDEN,
            "签名校验失败",
        )


class TestTrustRegistry:
    def test_trust_flow_and_tamper(self, config_store):
        raw_registry = json.dumps({"centerA": {"k1": "fp1"}})
        config_store[svc.TRUSTED_CENTER_KEYS_CONFIG_KEY] = raw_registry
        # 已信任且指纹一致
        assert svc._ensure_center_key_trusted("centerA", "k1", "fp1", trust_center_key=False) is False
        # 同 key_id 在不同中心下指纹不同 → 篡改
        _assert_error(
            lambda: svc._ensure_center_key_trusted("centerB", "k1", "fp2", trust_center_key=True),
            CODE_TAMPER,
        )
        # 未信任且未显式信任 → 拒绝
        _assert_error(
            lambda: svc._ensure_center_key_trusted("centerA", "k2", "fp2", trust_center_key=False),
            CODE_KEY_UNTRUSTED,
            "fingerprint=fp2",
        )
        # 显式信任 → 登记
        assert svc._ensure_center_key_trusted("centerA", "k2", "fp2", trust_center_key=True) is True
        saved = json.loads(config_store[svc.TRUSTED_CENTER_KEYS_CONFIG_KEY])
        assert saved["centerA"]["k2"] == "fp2"


# ── 中心签发/下载 ────────────────────────────────────────────────────────────


class TestExportReceipt:
    def test_export_and_reuse(self, session, units):
        pkg, receipt, raw = _center_receipt(session, units)
        assert receipt.receipt_id and receipt.center_code == "000000"
        assert receipt.receipt_sha256 == hashlib.sha256(raw).hexdigest()
        assert receipt.receipt_signer_key_id and receipt.receipt_signer_fingerprint
        assert Path(receipt.receipt_file_path).is_file()
        # 幂等复用已有文件，不重签
        again = svc.export_receipt_package(session, pkg.package_id, center_unit_id=units.center.id)
        assert again.receipt_id == receipt.receipt_id

    def test_export_naive_and_default_now(self, session, units):
        _ensure_unit_key(session, units.center.id)
        pkg = _committed_package(session, units, seq=1)
        rec = svc.export_receipt_package(
            session, pkg.package_id, center_unit_id=units.center.id,
            now=datetime(2026, 12, 1, 0, 0),
        )
        assert rec.receipt_signed_at is not None
        pkg2 = _committed_package(session, units, seq=2)
        rec2 = svc.export_receipt_package(session, pkg2.package_id, center_unit_id=units.center.id)
        assert rec2.receipt_id

    def test_export_errors_and_regenerate_when_file_missing(self, session, units, tmp_path, monkeypatch):
        _ensure_unit_key(session, units.center.id)
        _assert_error(
            lambda: svc.export_receipt_package(session, "missing", center_unit_id=units.center.id),
            CODE_NOT_FOUND,
            "上报包不存在",
        )
        # 尚无回执行 → state
        _ensure_unit_key(session, units.g1.id)
        pkg_noreceipt = svc.export_unit_package(
            session, unit_id=units.g1.id, period="2026-12", seq=1,
            form_data={"form_a": []}, app_version="1.0.0",
        )
        _assert_error(
            lambda: svc.export_receipt_package(
                session, pkg_noreceipt.package_id, center_unit_id=units.center.id
            ),
            CODE_STATE,
            "可导出回执",
        )
        pkg = _committed_package(session, units, seq=2)
        # 中心单位不存在 / 类型不对
        _assert_error(
            lambda: svc.export_receipt_package(session, pkg.package_id, center_unit_id=99999),
            CODE_NOT_FOUND,
            "汇总中心单位不存在",
        )
        _assert_error(
            lambda: svc.export_receipt_package(session, pkg.package_id, center_unit_id=units.g1.id),
            CODE_NOT_FOUND,
            "汇总中心单位不存在",
        )
        # 停用中心
        units.center.status = "inactive"
        session.commit()
        _assert_error(
            lambda: svc.export_receipt_package(session, pkg.package_id, center_unit_id=units.center.id),
            CODE_FORBIDDEN,
            "已停用",
        )
        units.center.status = "active"
        # 中心编码为空
        original_code = units.center.unit_code
        units.center.unit_code = " "
        session.commit()
        _assert_error(
            lambda: svc.export_receipt_package(session, pkg.package_id, center_unit_id=units.center.id),
            CODE_INVALID,
            "编码不能为空",
        )
        units.center.unit_code = original_code
        session.commit()
        # get_active_key 异常
        orig_get_active = unit_key_service.get_active_key
        monkeypatch.setattr(
            unit_key_service, "get_active_key",
            MagicMock(side_effect=UnitKeyError("broken")),
        )
        _assert_error(
            lambda: svc.export_receipt_package(session, pkg.package_id, center_unit_id=units.center.id),
            CODE_KEY,
            "读取签名密钥失败",
        )
        monkeypatch.setattr(unit_key_service, "get_active_key", orig_get_active)
        # 没有启用密钥
        active = session.query(UnitPackageKey).filter_by(
            unit_id=units.center.id, status="active"
        ).first()
        active.status = "retired"
        session.commit()
        _assert_error(
            lambda: svc.export_receipt_package(session, pkg.package_id, center_unit_id=units.center.id),
            CODE_KEY,
            "没有可用的启用签名密钥",
        )
        active.status = "active"
        session.commit()
        # 签名报错
        orig_sign = unit_key_service.sign_package
        monkeypatch.setattr(
            unit_key_service, "sign_package", MagicMock(side_effect=UnitKeyError("sign fail"))
        )
        _assert_error(
            lambda: svc.export_receipt_package(session, pkg.package_id, center_unit_id=units.center.id),
            CODE_KEY,
            "签名失败",
        )
        monkeypatch.setattr(unit_key_service, "sign_package", orig_sign)
        # 成功签发一次
        rec = svc.export_receipt_package(session, pkg.package_id, center_unit_id=units.center.id)
        old_id = rec.receipt_id
        # 文件指向导出目录以外 → 视为不存在，重新签发
        elsewhere = tmp_path / "elsewhere.rcpt"
        elsewhere.write_bytes(b"x")
        rec.receipt_file_path = str(elsewhere)
        session.commit()
        rec2 = svc.export_receipt_package(session, pkg.package_id, center_unit_id=units.center.id)
        assert rec2.receipt_id != old_id

    def test_build_receipt_zip_oversize(self, monkeypatch):
        doc = _valid_doc()
        sig = {"key_id": "uk_1", "signature": "aa", "signed_at": doc["issued_at"]}
        monkeypatch.setattr(svc, "MAX_RECEIPT_BYTES", 10)
        _assert_error(lambda: svc._build_receipt_zip(doc, sig), CODE_INVALID, "超过大小上限")

    def test_export_commit_conflict_cleans_file(self, session, units, monkeypatch):
        _ensure_unit_key(session, units.center.id)
        pkg = _committed_package(session, units)
        calls = {"n": 0}
        real_commit = session.commit

        def flaky():
            calls["n"] += 1
            if calls["n"] == 1:
                raise IntegrityError("stmt", {}, Exception("dup"))
            return real_commit()

        monkeypatch.setattr(session, "commit", flaky)
        _assert_error(
            lambda: svc.export_receipt_package(
                session, pkg.package_id, center_unit_id=units.center.id
            ),
            CODE_CONFLICT,
        )
        out = svc.get_runtime_exports_path("report_receipts")
        assert not list(out.glob("*.rcpt"))


class TestDownloadReceipt:
    def test_download_errors_and_success(self, session, units, tmp_path):
        _assert_error(
            lambda: svc.get_receipt_file_for_download(session, "missing"), CODE_NOT_FOUND, "回执不存在"
        )
        pkg = _committed_package(session, units)
        receipt = session.query(ReportReceipt).filter_by(package_id=pkg.package_id).one()
        receipt.receipt_file_path = None
        session.commit()
        _assert_error(
            lambda: svc.get_receipt_file_for_download(session, pkg.package_id),
            CODE_NOT_FOUND,
            "尚未生成",
        )
        elsewhere = tmp_path / "evil.rcpt"
        elsewhere.write_bytes(b"x")
        receipt.receipt_file_path = str(elsewhere)
        session.commit()
        _assert_error(
            lambda: svc.get_receipt_file_for_download(session, pkg.package_id),
            CODE_STATE,
            "路径不合法",
        )
        _ensure_unit_key(session, units.center.id)
        receipt.receipt_file_path = None
        session.commit()
        signed = svc.export_receipt_package(session, pkg.package_id, center_unit_id=units.center.id)
        path, name = svc.get_receipt_file_for_download(session, pkg.package_id)
        assert path.is_file() and name.endswith(".rcpt")
        path.unlink()
        _assert_error(
            lambda: svc.get_receipt_file_for_download(session, pkg.package_id),
            CODE_NOT_FOUND,
            "不存在或已被清理",
        )
        assert signed.receipt_file_path


# ── 基层导入/回执状态 ────────────────────────────────────────────────────────


class TestImportReceipt:
    def test_import_requires_explicit_trust_then_is_idempotent(self, session, units, config_store):
        pkg, _receipt, raw = _center_receipt(session, units)
        _reset_to_base(session, pkg)
        _assert_error(
            lambda: svc.import_receipt_package(session, raw, unit_id=units.g1.id, actor_id=5),
            CODE_KEY_UNTRUSTED,
            "trust_center_key=true",
        )
        receipt, already, trusted = svc.import_receipt_package(
            session, raw, unit_id=units.g1.id, actor_id=5, trust_center_key=True
        )
        assert already is False and trusted is True
        assert receipt.result == "accepted" and receipt.acknowledged_by == 5
        assert receipt.acknowledged_at is not None and receipt.receipt_sha256
        assert receipt.receipt_signer_key_id and receipt.receipt_signer_fingerprint
        row = session.query(ReportPackage).filter_by(package_id=pkg.package_id).one()
        assert row.status == "committed"
        again, already2, trusted2 = svc.import_receipt_package(
            session, raw, unit_id=units.g1.id, actor_id=6
        )
        assert already2 is True and trusted2 is False
        assert again.acknowledged_by == 6
        assert json.loads(config_store[svc.TRUSTED_CENTER_KEYS_CONFIG_KEY])

    def test_import_new_receipt_replaces_previous(self, session, units):
        pkg, _receipt, raw = _center_receipt(session, units)
        _reset_to_base(session, pkg)
        svc.import_receipt_package(
            session, raw, unit_id=units.g1.id, actor_id=5, trust_center_key=True
        )
        # 中心撤回并重签 → 新结果 revoked
        pkg_row = session.query(ReportPackage).filter_by(package_id=pkg.package_id).one()
        pkg_row.status = "committed"
        session.commit()
        svc.revoke_package(session, pkg.package_id)
        new_receipt = svc.export_receipt_package(
            session, pkg.package_id, center_unit_id=units.center.id
        )
        new_raw = Path(new_receipt.receipt_file_path).read_bytes()
        # 模拟基层仍持有旧回执行，并保留旧 receipt_sha；导入新回执应更新结果与包状态
        _reset_to_base_status_only(session, pkg, raw)
        updated, already, trusted = svc.import_receipt_package(
            session, new_raw, unit_id=units.g1.id, actor_id=7
        )
        assert already is False and trusted is False
        assert updated.result == "revoked"
        assert session.query(ReportPackage).filter_by(package_id=pkg.package_id).one().status == "revoked"

    def test_import_validation_errors(self, session, units):
        pkg, _receipt, raw = _center_receipt(session, units)
        _reset_to_base(session, pkg)
        parsed = svc.parse_receipt_package(raw)
        good = parsed["receipt"]

        # 单位不存在 / 停用 / 编码不匹配
        _assert_error(
            lambda: svc.import_receipt_package(session, raw, unit_id=99999),
            CODE_FORBIDDEN,
        )
        _assert_error(
            lambda: svc.import_receipt_package(session, raw, unit_id=units.g3.id),
            CODE_FORBIDDEN,
        )
        _assert_error(
            lambda: svc.import_receipt_package(session, raw, unit_id=units.g2.id),
            CODE_FORBIDDEN,
            "不属于本单位",
        )
        # 回执对应包缺失
        row = session.query(ReportPackage).filter_by(package_id=pkg.package_id).one()
        session.delete(row)
        session.commit()
        _assert_error(
            lambda: svc.import_receipt_package(session, raw, unit_id=units.g1.id),
            CODE_FORBIDDEN,
            "上报包不存在",
        )
        # 恢复包但内容不一致
        restored = ReportPackage(
            package_id=good["package_id"],
            unit_id=units.g1.id,
            unit_code=good["unit_code"],
            period=good["period"],
            seq=good["seq"],
            file_path="x.mrpack",
            sha256="0" * 64,
            signature="sig",
            signer_key_id="uk_x",
            status="received",
        )
        session.add(restored)
        session.commit()
        _assert_error(
            lambda: svc.import_receipt_package(session, raw, unit_id=units.g1.id),
            CODE_TAMPER,
            "不一致",
        )

    def test_import_commit_conflict_rolls_back(self, session, units, monkeypatch):
        pkg, _receipt, raw = _center_receipt(session, units)
        _reset_to_base(session, pkg)
        monkeypatch.setattr(
            session, "commit",
            MagicMock(side_effect=IntegrityError("stmt", {}, Exception("dup"))),
        )
        _assert_error(
            lambda: svc.import_receipt_package(
                session, raw, unit_id=units.g1.id, trust_center_key=True
            ),
            CODE_CONFLICT,
            "回执写入冲突",
        )

    def test_receipt_for_reset_and_list(self, session, units):
        pkg = _committed_package(session, units)
        receipt = session.query(ReportReceipt).filter_by(package_id=pkg.package_id).one()
        receipt.receipt_id = "rid"
        receipt.receipt_sha256 = "a" * 64
        receipt.acknowledged_by = 3
        session.commit()
        svc.revoke_package(session, pkg.package_id)
        session.refresh(receipt)
        assert receipt.result == "revoked"
        assert receipt.receipt_id is None and receipt.receipt_sha256 is None
        assert receipt.acknowledged_by is None
        pkg2 = _committed_package(session, units, seq=2)
        same = svc._receipt_for(session, pkg2, "accepted", "上报包已提交并接收")
        session.commit()
        assert same.result == "accepted"
        assert len(svc.list_receipts(session, unit_id=units.g1.id)) == 2
        assert len(svc.list_receipts(session, unit_id=units.g1.id, package_id=pkg.package_id)) == 1
        assert svc.list_receipts(session, unit_id=units.g1.id, package_id="other") == []
        assert svc.list_receipts(session, unit_id=units.g2.id) == []
        # 三种回执结果映射
        for result, status in (("accepted", "committed"), ("archived", "archived"), ("revoked", "revoked")):
            row = ReportPackage(
                package_id=str(uuid.uuid4()), unit_id=units.g1.id, unit_code="100001",
                period="2026-12", seq=1, file_path="x", sha256="a" * 64, signature="s",
                signer_key_id="k", status="received",
            )
            svc._apply_receipt_to_package(row, result)
            assert row.status == status


def _reset_to_base_status_only(session, pkg, old_raw: bytes):
    """保留既有回执行（模拟基层已导入旧回执），但把 receipt_sha 留在旧值。"""
    row = session.query(ReportReceipt).filter_by(package_id=pkg.package_id).one()
    row.receipt_sha256 = hashlib.sha256(old_raw).hexdigest()
    row.receipt_id = str(uuid.uuid4())
    row.result = "accepted"
    pkg_row = session.query(ReportPackage).filter_by(package_id=pkg.package_id).one()
    pkg_row.status = "committed"
    session.commit()


# ── API 层 ──────────────────────────────────────────────────────────────────


def _center_user(unit_id=None):
    return SimpleNamespace(id=1, username="center", principal_type="center_admin", unit_id=unit_id)


def _unit_user(unit_id, principal_type="unit_admin"):
    return SimpleNamespace(
        id=2, username="u1", principal_type=principal_type, unit_id=unit_id, unit_code="100001"
    )


class TestReceiptApi:
    @pytest.mark.asyncio
    async def test_center_key_endpoints(self, session, units, monkeypatch):
        from app.api.v1 import center as center_api

        audit = MagicMock()
        monkeypatch.setattr(center_api, "log_audit", audit)
        # 未绑定 unit_id，仅一个中心 → 回退选中
        keys = await list_center_keys(current_user=_center_user(), db=session)
        assert keys["data"]["total"] == 0
        # 账号显式绑定中心单位
        bound = await list_center_keys(current_user=_center_user(unit_id=units.center.id), db=session)
        assert bound["data"]["total"] == 0
        created = await create_center_key(
            CenterKeyValidDaysRequest(valid_days=30), current_user=_center_user(), db=session
        )
        assert created["data"]["key_id"]
        assert created["data"]["status"] == "active"
        # 再次生成冲突 → 409
        with pytest.raises(HTTPException) as ei:
            await create_center_key(CenterKeyValidDaysRequest(), current_user=_center_user(), db=session)
        assert ei.value.status_code == 409
        rotated = await rotate_center_key(
            CenterKeyValidDaysRequest(), current_user=_center_user(), db=session
        )
        assert rotated["data"]["status"] == "active"
        assert audit.call_count == 2
        # 轮换服务报错 → 映射 HTTP 错误（非 200）
        from app.services.unit_key_service import UnitKeyError

        with monkeypatch.context() as mp:
            mp.setattr(
                center_api.unit_key_service, "rotate_key",
                MagicMock(side_effect=UnitKeyError("bad", "conflict")),
            )
            with pytest.raises(HTTPException) as e_rot:
                await rotate_center_key(
                    CenterKeyValidDaysRequest(), current_user=_center_user(), db=session
                )
            assert e_rot.value.status_code == 409
        # 非中心主体 / 绑定错误单位 / 无中心
        with pytest.raises(HTTPException) as e2:
            await list_center_keys(current_user=_unit_user(units.g1.id), db=session)
        assert e2.value.status_code == 403
        with pytest.raises(HTTPException) as e3:
            await list_center_keys(current_user=_center_user(unit_id=units.g1.id), db=session)
        assert e3.value.status_code == 404
        # 无中心单位
        session.query(Unit).update({Unit.unit_type: "grassroots"})
        session.commit()
        with pytest.raises(HTTPException) as e4:
            await list_center_keys(current_user=_center_user(), db=session)
        assert e4.value.status_code == 404
        # 多个中心且未绑定
        session.query(Unit).filter(Unit.id == units.center.id).update({Unit.unit_type: "center"})
        session.query(Unit).filter(Unit.id == units.g1.id).update({Unit.unit_type: "center"})
        session.commit()
        with pytest.raises(HTTPException) as e5:
            await list_center_keys(current_user=_center_user(), db=session)
        assert e5.value.status_code == 400

    @pytest.mark.asyncio
    async def test_center_export_and_download_endpoints(self, session, units, monkeypatch):
        from app.api.v1 import center as center_api

        audit = MagicMock()
        monkeypatch.setattr(center_api, "log_audit", audit)
        _ensure_unit_key(session, units.center.id)
        pkg = _committed_package(session, units)
        resp = await export_center_report_receipt(
            pkg.package_id, current_user=_center_user(), db=session
        )
        data = resp["data"]
        assert data["file_name"].endswith(".rcpt")
        assert data["download_url"].endswith("/receipt/download")
        assert audit.call_args.args[0].value == "report_receipt_export"

        file_resp = await download_center_report_receipt(
            pkg.package_id, current_user=_center_user(), db=session
        )
        assert Path(file_resp.path).is_file()

        # 不存在的包 → 404，写拒绝审计
        audit.reset_mock()
        with pytest.raises(HTTPException) as ei:
            await export_center_report_receipt("missing", current_user=_center_user(), db=session)
        assert ei.value.status_code == 404
        # 未生成回执 → 409 状态错误，写拒绝审计
        pkg2 = ReportPackage(
            package_id=str(uuid.uuid4()), unit_id=units.g1.id, unit_code="100001",
            period="2026-12", seq=9, file_path="x", sha256="a" * 64, signature="s",
            signer_key_id="k", status="validated",
        )
        session.add(pkg2)
        session.commit()
        audit.reset_mock()
        with pytest.raises(HTTPException) as ei2:
            await export_center_report_receipt(
                pkg2.package_id, current_user=_center_user(), db=session
            )
        assert ei2.value.status_code == 409
        assert audit.call_count >= 1
        # 下载不存在回执 → 404
        with pytest.raises(HTTPException) as ei3:
            await download_center_report_receipt("missing", current_user=_center_user(), db=session)
        assert ei3.value.status_code == 404
        # 非中心主体
        with pytest.raises(HTTPException) as ei4:
            await export_center_report_receipt(
                pkg.package_id, current_user=_unit_user(units.g1.id), db=session
            )
        assert ei4.value.status_code == 403

    @pytest.mark.asyncio
    async def test_unit_import_and_list_endpoints(self, session, units, monkeypatch):
        from app.api.v1 import unit as unit_api

        audit = MagicMock()
        monkeypatch.setattr(unit_api, "log_audit", audit)
        pkg, _receipt, raw = _center_receipt(session, units)
        _reset_to_base(session, pkg)

        def upload(data: bytes) -> UploadFile:
            return UploadFile(file=io.BytesIO(data), filename="x.rcpt")

        # 权限：filler 403 / 中心 403 / 未绑定 403
        with pytest.raises(HTTPException) as e1:
            await import_my_unit_receipt(
                file=upload(raw),
                current_user=_unit_user(units.g1.id, "filler"), db=session,
            )
        assert e1.value.status_code == 403
        with pytest.raises(HTTPException) as e2:
            await import_my_unit_receipt(file=upload(raw), current_user=_center_user(), db=session)
        assert e2.value.status_code == 403
        # 未信任 → 409 + 拒绝审计
        with pytest.raises(HTTPException) as e3:
            await import_my_unit_receipt(
                file=upload(raw), current_user=_unit_user(units.g1.id), db=session
            )
        assert e3.value.status_code == 409
        assert audit.call_args.args[0].value == "report_receipt_rejected"

        audit.reset_mock()
        resp = await import_my_unit_receipt(
            file=upload(raw), trust_center_key=True,
            current_user=_unit_user(units.g1.id), db=session,
        )
        data = resp["data"]
        assert data["already_imported"] is False and data["trusted_new_key"] is True
        assert data["receipt"]["result"] == "accepted"
        actions = [call.args[0].value for call in audit.call_args_list]
        assert "center_key_trusted" in actions and "report_receipt_ack" in actions

        listed = await list_my_unit_receipts(
            package_id=pkg.package_id, current_user=_unit_user(units.g1.id, "filler"), db=session
        )
        assert listed["data"]["total"] == 1
        with pytest.raises(HTTPException) as e4:
            await list_my_unit_receipts(current_user=_center_user(), db=session)
        assert e4.value.status_code == 403
