# -*- coding: utf-8 -*-
"""P1 上报包服务全分支测试：解析、验签、导入/校验/提交/撤回、回执与导出。"""
from __future__ import annotations

import hashlib
import io
import json
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import sessionmaker

from app.models.report_package import (
    REPORT_PACKAGE_SCHEMA_VERSION,
    ReportPackage,
    ReportReceipt,
)
from app.models.unit import Unit, UnitGrant
from app.models.unit_package_key import UnitPackageKey
from app.services import report_package_service as svc
from app.services import unit_key_service

CODE_INVALID = svc.CODE_INVALID
CODE_TAMPER = svc.CODE_TAMPER
CODE_CONFLICT = svc.CODE_CONFLICT
CODE_FORBIDDEN = svc.CODE_FORBIDDEN
CODE_NOT_FOUND = svc.CODE_NOT_FOUND
CODE_STATE = svc.CODE_STATE
CODE_KEY = svc.CODE_KEY


# ── fixtures ────────────────────────────────────────────────────────────────


@pytest.fixture()
def session(tmp_path):
    engine = sa.create_engine(f"sqlite:///{(tmp_path / 'rp.db').as_posix()}")
    Unit.__table__.create(engine)
    UnitPackageKey.__table__.create(engine)
    UnitGrant.__table__.create(engine)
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
    monkeypatch.setattr(svc, "get_runtime_exports_path", lambda sub="": root / sub)
    return root


@pytest.fixture()
def units(session):
    center = Unit(unit_code="000000", name="汇总中心", unit_type="center")
    session.add(center)
    session.flush()
    g1 = Unit(unit_code="100001", name="甲乡", unit_type="grassroots", parent_id=center.id)
    g2 = Unit(unit_code="100002", name="乙乡", unit_type="grassroots", parent_id=center.id)
    g3 = Unit(unit_code="100003", name="停用乡", unit_type="grassroots", parent_id=center.id)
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
    return SimpleNamespace(center=center, g1=g1, g2=g2, g3=g3)


def _key(session, unit_id, *, valid_days=None, now=None):
    return unit_key_service.generate_key(session, unit_id, valid_days=valid_days, now=now)


def _export_raw(
    session,
    unit_id,
    *,
    period="2026-12",
    seq=1,
    form_data=None,
    base_package_id=None,
    app_version="1.0.0",
    now=None,
):
    if form_data is None:
        form_data = {"form_a": [{"n": 1}]}
    pkg = svc.export_unit_package(
        session,
        unit_id=unit_id,
        period=period,
        seq=seq,
        form_data=form_data,
        base_package_id=base_package_id,
        app_version=app_version,
        now=now,
    )
    raw = Path(pkg.file_path).read_bytes()
    return pkg, raw


def _make_raw(session, unit_id, **kwargs):
    pkg, raw = _export_raw(session, unit_id, **kwargs)
    session.delete(pkg)
    session.commit()
    return raw


def _members(raw: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        return {name: zf.read(name) for name in zf.namelist()}


def _zip(members: dict[str, bytes], *, duplicate: str | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content in members.items():
            zf.writestr(name, content)
        if duplicate is not None:
            zf.writestr(duplicate, b"dup")
    return buf.getvalue()


def _valid_manifest(form_keys=("form_a",), rows=None, **overrides):
    keys = list(form_keys)
    rows = rows if rows is not None else {key: [{"n": 1}] for key in keys}
    files = []
    data: dict[str, bytes] = {}
    for key in keys:
        body = b"".join(svc.canonical_json_bytes(row) + b"\n" for row in rows.get(key, []))
        name = f"data/form_{key}.jsonl"
        data[name] = body
        files.append(
            {"name": name, "sha256": hashlib.sha256(body).hexdigest(), "rows": len(rows.get(key, []))}
        )
    manifest = {
        "schema_version": REPORT_PACKAGE_SCHEMA_VERSION,
        "package_id": str(uuid.uuid4()),
        "package_type": "report",
        "unit_code": "100001",
        "unit_name": "甲乡",
        "period": "2026-12",
        "seq": 1,
        "base_package_id": None,
        "created_at": "2026-12-01T00:00:00+00:00",
        "app_version": "1.0.0",
        "record_count": sum(len(rows.get(key, [])) for key in keys),
        "form_keys": keys,
        "files": files,
        "signer_key_id": "uk_test",
    }
    manifest.update(overrides)
    return manifest, data


def _build_manifest_bytes(manifest, data, *, manifest_raw=None):
    manifest_bytes = manifest_raw if manifest_raw is not None else svc.canonical_json_bytes(manifest)
    sig_key = manifest.get("signer_key_id") if isinstance(manifest, dict) else "uk_test"
    sig = {
        "key_id": sig_key if isinstance(sig_key, str) else "uk_test",
        "signature": "aa",
        "signed_at": "2026-12-01T00:00:00+00:00",
    }
    lines = [f"{hashlib.sha256(manifest_bytes).hexdigest()}  manifest.json"]
    for name, content in data.items():
        lines.append(f"{hashlib.sha256(content).hexdigest()}  {name}")
    members = {"manifest.json": manifest_bytes}
    members.update(data)
    members["checksums.sha256"] = ("\n".join(lines) + "\n").encode("utf-8")
    members["signature.ed25519"] = svc.canonical_json_bytes(sig)
    return _zip(members)


def _rewrite_manifest(raw: bytes, mutate) -> bytes:
    members = _members(raw)
    manifest = json.loads(members["manifest.json"])
    mutate(manifest)
    manifest_bytes = svc.canonical_json_bytes(manifest)
    members["manifest.json"] = manifest_bytes
    lines = []
    for line in members["checksums.sha256"].decode("utf-8").splitlines():
        if line.endswith("  manifest.json"):
            lines.append(f"{hashlib.sha256(manifest_bytes).hexdigest()}  manifest.json")
        else:
            lines.append(line)
    members["checksums.sha256"] = ("\n".join(lines) + "\n").encode("utf-8")
    return _zip(members)


def _rewrite_signature(raw: bytes, **changes) -> bytes:
    """改写 signature.ed25519 头（不重签 manifest），用于校验签名时间绑定。"""
    members = _members(raw)
    signature = json.loads(members["signature.ed25519"])
    signature.update(changes)
    members["signature.ed25519"] = svc.canonical_json_bytes(signature)
    return _zip(members)


def _assert_error(fn, code=None, message_part=None):
    with pytest.raises(svc.ReportPackageError) as ei:
        fn()
    if code is not None:
        assert ei.value.code == code
    if message_part is not None:
        assert message_part in str(ei.value)
    return ei.value


def _import(session, units, **kwargs):
    if session.query(UnitPackageKey).filter_by(unit_id=units.g1.id).first() is None:
        _key(session, units.g1.id, now=datetime(2026, 1, 1, tzinfo=timezone.utc))
    raw = _make_raw(
        session,
        units.g1.id,
        now=kwargs.pop("now", datetime(2026, 12, 1, tzinfo=timezone.utc)),
        **kwargs,
    )
    pkg, _ = svc.import_package(session, raw)
    return pkg


# ── 基础工具与模型 ──────────────────────────────────────────────────────────


class TestJsonAndModel:
    def test_canonical_json_success_and_rejects_nan(self):
        assert svc.canonical_json_bytes({"b": 1, "a": 2}) == b'{"a":2,"b":1}'
        with pytest.raises(ValueError):
            svc.canonical_json_bytes({"x": float("nan")})

    def test_strict_json_valid_nan_infinity_and_duplicate(self):
        assert svc._loads_strict('{"a": 1}') == {"a": 1}
        for token in ("NaN", "Infinity", "-Infinity"):
            with pytest.raises(ValueError):
                svc._loads_strict(f'{{"x": {token}}}')
        with pytest.raises(ValueError):
            svc._loads_strict('{"x": 1, "x": 2}')

    def test_parse_iso_errors_and_utc(self):
        with pytest.raises(ValueError):
            svc._parse_iso(None)
        with pytest.raises(ValueError):
            svc._parse_iso("")
        with pytest.raises(ValueError):
            svc._parse_iso("2026-01-01T00:00:00")
        assert svc._parse_iso("2026-01-01T08:00:00+08:00").tzinfo is timezone.utc
        assert svc._parse_iso("2026-01-01T00:00:00Z").tzinfo is timezone.utc

    def test_report_package_and_receipt_to_dict(self):
        pkg = ReportPackage(
            package_id=str(uuid.uuid4()),
            unit_id=1,
            unit_code="100001",
            period="2026-12",
            seq=1,
            file_path="p.mrpack",
            file_size=1,
            sha256="a" * 64,
            signature="aa",
            signer_key_id="uk_1",
            record_count=0,
            status="received",
        )
        d = pkg.to_dict()
        assert d["package_id"] == pkg.package_id
        assert d["created_at"] is None
        assert d["received_at"] is None
        pkg.received_at = datetime(2026, 12, 1, tzinfo=timezone.utc)
        pkg.validated_at = datetime(2026, 12, 1, tzinfo=timezone.utc)
        pkg.committed_at = datetime(2026, 12, 1, tzinfo=timezone.utc)
        pkg.revoked_at = datetime(2026, 12, 1, tzinfo=timezone.utc)
        payload = pkg.to_dict()
        for key in ("received_at", "validated_at", "committed_at", "revoked_at"):
            assert payload[key].startswith("2026-12-01T00:00:00")

        receipt = ReportReceipt(
            package_id=pkg.package_id,
            unit_id=1,
            unit_code="100001",
            period="2026-12",
            seq=1,
            result="accepted",
        )
        assert receipt.to_dict()["acknowledged_at"] is None
        assert receipt.to_dict()["created_at"] is None
        receipt.acknowledged_at = datetime(2026, 12, 2, tzinfo=timezone.utc)
        assert receipt.to_dict()["acknowledged_at"].startswith("2026-12-02T00:00:00")


# ── 文件/提交清理 helper ────────────────────────────────────────────────────


class TestFileAndCommitHelpers:
    def test_remove_file_quietly_missing_existing_and_directory(self, tmp_path):
        svc._remove_file_quietly(tmp_path / "missing.mrpack")
        target = tmp_path / "present.mrpack"
        target.write_bytes(b"x")
        svc._remove_file_quietly(target)
        assert not target.exists()
        # 目录无法 unlink → 捕获 OSError 仅告警
        folder = tmp_path / "dir"
        folder.mkdir()
        svc._remove_file_quietly(folder)
        assert folder.exists()

    def test_ensure_output_dir_success_and_file_in_way(self, tmp_path):
        target = tmp_path / "a" / "b"
        svc._ensure_output_dir(target)
        assert target.is_dir()
        blocker = tmp_path / "blocker"
        blocker.write_text("x", encoding="utf-8")
        err = _assert_error(lambda: svc._ensure_output_dir(blocker), CODE_STATE, "输出目录")
        assert isinstance(err.__cause__, OSError)

    def test_write_package_file_success_and_oserror(self, tmp_path):
        target = tmp_path / "ok.mrpack"
        svc._write_package_file(target, b"data")
        assert target.read_bytes() == b"data"
        folder = tmp_path / "as_dir"
        folder.mkdir()
        err = _assert_error(lambda: svc._write_package_file(folder, b"x"), CODE_STATE, "落盘失败")
        assert isinstance(err.__cause__, OSError)

    def test_commit_or_cleanup_success_integrity_and_other(self, tmp_path):
        db = MagicMock()
        ok_path = tmp_path / "ok.mrpack"
        svc._commit_or_cleanup(db, ok_path, "冲突")
        db.commit.assert_called_once()

        path = tmp_path / "a.mrpack"
        path.write_bytes(b"x")
        db = MagicMock()
        db.commit.side_effect = IntegrityError("stmt", {}, Exception("dup"))
        err = _assert_error(lambda: svc._commit_or_cleanup(db, path, "冲突"), CODE_CONFLICT, "冲突")
        assert isinstance(err.__cause__, IntegrityError)
        db.rollback.assert_called_once()
        assert not path.exists()

        path2 = tmp_path / "b.mrpack"
        path2.write_bytes(b"x")
        db2 = MagicMock()
        db2.commit.side_effect = OperationalError("stmt", {}, Exception("down"))
        with pytest.raises(OperationalError):
            svc._commit_or_cleanup(db2, path2, "冲突")
        db2.rollback.assert_called_once()
        assert not path2.exists()


# ── ZIP 读取与文件名校验 ────────────────────────────────────────────────────


class TestReadZip:
    def test_check_member_name_variants(self):
        for name in ("", "../evil", "a\\b", "/abs", "a\x00b", "data//x", "./x", "foo.txt"):
            _assert_error(lambda name=name: svc._check_member_name(name), CODE_INVALID)
        for name in ("manifest.json", "checksums.sha256", "signature.ed25519", "README.txt"):
            svc._check_member_name(name)
        svc._check_member_name("data/form_form_a.jsonl")

    def test_empty_nonbytes_oversize_and_bad_zip(self, monkeypatch):
        _assert_error(lambda: svc._read_zip(b""), CODE_INVALID, "为空")
        _assert_error(lambda: svc._read_zip("not bytes"), CODE_INVALID, "为空")  # type: ignore[arg-type]
        monkeypatch.setattr(svc, "MAX_PACKAGE_BYTES", 3)
        _assert_error(lambda: svc._read_zip(b"x" * 4), CODE_INVALID, "超过大小上限")
        monkeypatch.setattr(svc, "MAX_PACKAGE_BYTES", 1024)
        _assert_error(lambda: svc._read_zip(b"not a zip"), CODE_INVALID, "无法读取")
        # bytearray 正常接收（后续走缺成员校验）
        raw = bytearray(_zip({}))
        _assert_error(lambda: svc._read_zip(bytes(raw)), CODE_INVALID, "缺少 manifest.json")

    def test_max_members(self, monkeypatch):
        raw = _zip({"manifest.json": b"{}", "README.txt": b"x"})
        monkeypatch.setattr(svc, "MAX_ZIP_MEMBERS", 1)
        _assert_error(lambda: svc._read_zip(raw), CODE_INVALID, "成员数量")

    def test_bad_member_names_from_zip(self):
        for name in ("../evil", "a\\b", "/abs", "foo.txt", "./x", "data//x"):
            raw = _zip({name: b"x"})
            _assert_error(lambda raw=raw: svc._read_zip(raw), CODE_INVALID)

    def test_duplicate_and_directory_member(self):
        members = {
            "manifest.json": b"{}",
            "checksums.sha256": b"",
            "signature.ed25519": b"",
        }
        raw = _zip(members, duplicate="manifest.json")
        _assert_error(lambda: svc._read_zip(raw), CODE_INVALID, "重复成员")
        # 目录项在文件名校验阶段即被拒绝
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("data/", b"")
        _assert_error(lambda: svc._read_zip(buf.getvalue()), CODE_INVALID)

    def test_encrypted_member(self, monkeypatch):
        class FakeInfo:
            filename = "manifest.json"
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
        _assert_error(lambda: svc._read_zip(b"data"), CODE_INVALID, "加密")

    def test_declared_too_large_and_actual_too_large(self, monkeypatch):
        raw = _zip({"manifest.json": b"{}"})
        monkeypatch.setattr(svc, "MAX_UNCOMPRESSED_BYTES", 0)
        _assert_error(lambda: svc._read_zip(raw), CODE_INVALID, "解压后大小")

        monkeypatch.setattr(svc, "MAX_UNCOMPRESSED_BYTES", 1024 * 1024)
        monkeypatch.setattr(
            svc, "read_zip_member", MagicMock(side_effect=HTTPException(status_code=413))
        )
        _assert_error(lambda: svc._read_zip(raw), CODE_INVALID, "解压后大小")

    def test_missing_required_member_variants(self):
        _assert_error(lambda: svc._read_zip(_zip({})), CODE_INVALID, "缺少 manifest.json")
        _assert_error(
            lambda: svc._read_zip(_zip({"manifest.json": b"{}"})),
            CODE_INVALID,
            "缺少 checksums.sha256",
        )
        _assert_error(
            lambda: svc._read_zip(
                _zip({"manifest.json": b"{}", "checksums.sha256": b""})
            ),
            CODE_INVALID,
            "缺少 signature.ed25519",
        )


# ── manifest / checksums / signature / parse ────────────────────────────────


class TestManifestValidation:
    def _assert_err(self, manifest, data=None, message_part=None):
        if data is None:
            _, data = _valid_manifest()
        raw = _build_manifest_bytes(manifest, data)
        return _assert_error(lambda: svc.parse_package(raw), CODE_INVALID, message_part)

    def test_not_object_and_basic_fields(self):
        raw = _build_manifest_bytes([], {}, manifest_raw=b"[]")
        _assert_error(lambda: svc.parse_package(raw), CODE_INVALID, "JSON 对象")
        m, d = _valid_manifest(schema_version="1.0")
        self._assert_err(m, d, "schema_version")
        m, d = _valid_manifest(package_type="task")
        self._assert_err(m, d, "package_type")

    def test_package_id_invalid_variants(self):
        for bad in ("not-uuid", None, str(uuid.uuid1())):
            m, d = _valid_manifest(package_id=bad)
            self._assert_err(m, d)
        m, d = _valid_manifest()
        m["package_id"] = m["package_id"].upper()
        self._assert_err(m, d)

    def test_unit_code_unit_name_period(self):
        m, d = _valid_manifest(unit_code="12345")
        self._assert_err(m, d)
        m, d = _valid_manifest(unit_code=100001)
        self._assert_err(m, d)
        m, d = _valid_manifest(unit_name="   ")
        self._assert_err(m, d)
        m, d = _valid_manifest(unit_name=123)
        self._assert_err(m, d)
        m, d = _valid_manifest(period="2026-13")
        self._assert_err(m, d)
        m, d = _valid_manifest(period=202612)
        self._assert_err(m, d)

    def test_seq_base_created_app_version(self):
        m, d = _valid_manifest(seq=True)
        self._assert_err(m, d)
        m, d = _valid_manifest(seq=0)
        self._assert_err(m, d)
        m, d = _valid_manifest(seq="1")
        self._assert_err(m, d)
        m, d = _valid_manifest(base_package_id="")
        self._assert_err(m, d)
        m, d = _valid_manifest(base_package_id=123)
        self._assert_err(m, d)
        m, d = _valid_manifest(base_package_id="prev-pkg")
        assert self._parse_ok(m, d)["base_package_id"] == "prev-pkg"
        m, d = _valid_manifest(created_at="2026-01-01T00:00:00")
        self._assert_err(m, d)
        m, d = _valid_manifest(created_at=123)
        self._assert_err(m, d)
        m, d = _valid_manifest(app_version=" ")
        self._assert_err(m, d)
        m, d = _valid_manifest(app_version=123)
        self._assert_err(m, d)

    def _parse_ok(self, m, d):
        return svc.parse_package(_build_manifest_bytes(m, d))["manifest"]

    def test_record_count_and_form_keys(self):
        m, d = _valid_manifest(record_count=True)
        self._assert_err(m, d)
        m, d = _valid_manifest(record_count=-1)
        self._assert_err(m, d)
        m, d = _valid_manifest()
        m["form_keys"] = "form_a"
        self._assert_err(m, d)
        m, d = _valid_manifest()
        m["form_keys"] = []
        self._assert_err(m, d)
        m, d = _valid_manifest(form_keys=[])
        self._assert_err(m, d)
        m, d = _valid_manifest(form_keys=["bad-key"])
        self._assert_err(m, d)
        m, d = _valid_manifest(form_keys=[1])
        self._assert_err(m, d)
        m, d = _valid_manifest(form_keys=["form_a", "form_a"])
        self._assert_err(m, d)

    def test_files_structure(self):
        m, d = _valid_manifest()
        m["files"] = "not-list"
        self._assert_err(m, d)
        m, d = _valid_manifest()
        m["files"] = []
        self._assert_err(m, d)
        m, d = _valid_manifest()
        m["files"] = ["not-dict"]
        self._assert_err(m, d)
        m, d = _valid_manifest()
        m["files"][0]["name"] = "data/form_other.jsonl"
        self._assert_err(m, d)
        m, d = _valid_manifest()
        m["files"][0]["name"] = 123
        self._assert_err(m, d)
        m, d = _valid_manifest()
        m["files"][0]["sha256"] = "zz"
        self._assert_err(m, d)
        m, d = _valid_manifest()
        m["files"][0]["sha256"] = 123
        self._assert_err(m, d)
        m, d = _valid_manifest()
        m["files"][0]["rows"] = True
        self._assert_err(m, d)
        m, d = _valid_manifest()
        m["files"][0]["rows"] = -1
        self._assert_err(m, d)
        m, d = _valid_manifest()
        m["files"][0]["rows"] = "1"
        self._assert_err(m, d)
        m, d = _valid_manifest(rows={"form_a": [{"n": 1}], "form_b": [{"n": 2}]}, form_keys=["form_a", "form_b"])
        m["files"][1]["name"] = "data/form_form_a.jsonl"
        self._assert_err(m, d)
        m, d = _valid_manifest()
        m["record_count"] = 99
        self._assert_err(m, d)
        m, d = _valid_manifest(signer_key_id=" ")
        self._assert_err(m, d)
        m, d = _valid_manifest(signer_key_id=None)
        self._assert_err(m, d)

    def test_manifest_strict_json(self):
        m, d = _valid_manifest()
        raw = _build_manifest_bytes(m, d, manifest_raw=b"{}")
        _assert_error(lambda: svc.parse_package(raw), CODE_INVALID, "schema_version")
        for raw_manifest in (b'{"schema_version": NaN}', b'{"a":1,"a":2}', b"\xff\xfe"):
            raw = _build_manifest_bytes(m, d, manifest_raw=raw_manifest)
            _assert_error(lambda raw=raw: svc.parse_package(raw), CODE_INVALID, "manifest.json")


class TestChecksumsSignatureAndPayload:
    def test_checksums_errors_and_valid(self):
        _assert_error(lambda: svc._parse_checksums(b"\xff"), CODE_INVALID, "UTF-8")
        _assert_error(lambda: svc._parse_checksums(b"bad line\n"), CODE_INVALID, "格式非法")
        line = f"{'a' * 64}  manifest.json\n"
        _assert_error(
            lambda: svc._parse_checksums((line + line).encode()), CODE_INVALID, "重复路径"
        )
        assert svc._parse_checksums(b"") == {}
        parsed = svc._parse_checksums((f"{'A' * 64}  *manifest.json\n\n").encode())
        assert parsed["manifest.json"] == "a" * 64

    def test_signature_errors_and_valid(self):
        for raw in (b"\xff", b"not-json", b"[]", b'{"key_id":"k"}', b'{"key_id":"", "signature":"s", "signed_at":"t"}'):
            _assert_error(lambda raw=raw: svc._parse_signature(raw), CODE_INVALID)
        sig = svc._parse_signature(
            json.dumps({"key_id": "k", "signature": "s", "signed_at": "t"}).encode()
        )
        assert sig["key_id"] == "k"

    def test_structure_key_id_mismatch(self):
        m, d = _valid_manifest()
        raw = _build_manifest_bytes(m, d)
        members = _members(raw)
        sig = json.loads(members["signature.ed25519"])
        sig["key_id"] = "other"
        members["signature.ed25519"] = svc.canonical_json_bytes(sig)
        _assert_error(lambda: svc.parse_package(_zip(members)), CODE_INVALID, "key_id")

    def test_payload_success_blank_lines_and_multi_forms(self):
        m, d = _valid_manifest(
            form_keys=["form_a", "form_b"],
            rows={"form_a": [{"n": 1}, {"n": 2}], "form_b": [{"x": True}]},
        )
        raw = _build_manifest_bytes(m, d)
        members = _members(raw)
        body = b"\n" + members["data/form_form_a.jsonl"] + b"\n\n"
        members["data/form_form_a.jsonl"] = body
        # 同步 manifest 摘要与 checksums（保持结构自洽）
        m["files"][0]["sha256"] = hashlib.sha256(body).hexdigest()
        manifest_bytes = svc.canonical_json_bytes(m)
        members["manifest.json"] = manifest_bytes
        lines = [
            f"{hashlib.sha256(manifest_bytes).hexdigest()}  manifest.json",
            f"{hashlib.sha256(body).hexdigest()}  data/form_form_a.jsonl",
            f"{hashlib.sha256(members['data/form_form_b.jsonl']).hexdigest()}  data/form_form_b.jsonl",
        ]
        members["checksums.sha256"] = ("\n".join(lines) + "\n").encode("utf-8")
        parsed = svc.parse_package(_zip(members))
        assert parsed["data"]["form_a"] == [{"n": 1}, {"n": 2}]
        assert parsed["data"]["form_b"] == [{"x": True}]

    def test_payload_checksum_set_extra_missing_and_mismatch(self):
        m, d = _valid_manifest()
        raw = _build_manifest_bytes(m, d)
        members = _members(raw)
        # 校验和集合缺少 data 行
        members_bad = dict(members)
        members_bad["checksums.sha256"] = (
            f"{hashlib.sha256(members_bad['manifest.json']).hexdigest()}  manifest.json\n"
        ).encode()
        _assert_error(lambda: svc.parse_package(_zip(members_bad)), CODE_INVALID, "覆盖")

        # 未声明文件
        members_extra = _members(raw)
        members_extra["data/form_extra.jsonl"] = b""
        _assert_error(lambda: svc.parse_package(_zip(members_extra)), CODE_INVALID, "未声明")

        # 清单/校验和列出但 zip 缺 data 成员
        empty_sha = hashlib.sha256(b"").hexdigest()
        m2, d2 = _valid_manifest(rows={"form_a": []})
        m2["files"][0]["sha256"] = empty_sha
        members_missing = _members(_build_manifest_bytes(m2, d2))
        del members_missing["data/form_form_a.jsonl"]
        _assert_error(
            lambda: svc.parse_package(_zip(members_missing)),
            CODE_INVALID,
            "缺少 data/form_form_a.jsonl",
        )

        # checksum 不匹配（manifest 改一个空格）
        members_mismatch = _members(raw)
        members_mismatch["manifest.json"] = members_mismatch["manifest.json"] + b" "
        _assert_error(lambda: svc.parse_package(_zip(members_mismatch)), CODE_INVALID, "校验失败")

        # manifest 摘要与 checksums 中 data 摘要不一致
        m3, d3 = _valid_manifest()
        members3 = _members(_build_manifest_bytes(m3, d3))
        m3["files"][0]["sha256"] = "b" * 64
        manifest_bytes = svc.canonical_json_bytes(m3)
        members3["manifest.json"] = manifest_bytes
        lines = [
            f"{hashlib.sha256(manifest_bytes).hexdigest()}  manifest.json",
            f"{hashlib.sha256(members3['data/form_form_a.jsonl']).hexdigest()}  data/form_form_a.jsonl",
        ]
        members3["checksums.sha256"] = ("\n".join(lines) + "\n").encode("utf-8")
        _assert_error(lambda: svc.parse_package(_zip(members3)), CODE_INVALID, "摘要不一致")

    def test_payload_data_file_errors(self):
        body = b"\xff\xfe"
        m, d = _valid_manifest(rows={"form_a": []})
        m["files"][0]["sha256"] = hashlib.sha256(body).hexdigest()
        d["data/form_form_a.jsonl"] = body
        _assert_error(
            lambda: svc.parse_package(_build_manifest_bytes(m, d)), CODE_INVALID, "UTF-8"
        )

        for body in (b"not-json\n", b'{"a":NaN}\n', b'{"a":1,"a":2}\n'):
            m, d = _valid_manifest(rows={"form_a": []})
            m["files"][0]["sha256"] = hashlib.sha256(body).hexdigest()
            d["data/form_form_a.jsonl"] = body
            _assert_error(
                lambda m=m, d=d: svc.parse_package(_build_manifest_bytes(m, d)),
                CODE_INVALID,
                "JSONL",
            )

        body = b"[]\n"
        m, d = _valid_manifest(rows={"form_a": [{"a": 1}]})
        m["files"][0]["sha256"] = hashlib.sha256(body).hexdigest()
        d["data/form_form_a.jsonl"] = body
        _assert_error(
            lambda: svc.parse_package(_build_manifest_bytes(m, d)), CODE_INVALID, "JSON 对象"
        )

        body = b'{"a":1}\n'
        m, d = _valid_manifest(rows={"form_a": [{"a": 1}, {"a": 2}]})
        m["files"][0]["sha256"] = hashlib.sha256(body).hexdigest()
        d["data/form_form_a.jsonl"] = body
        _assert_error(
            lambda: svc.parse_package(_build_manifest_bytes(m, d)), CODE_INVALID, "行数"
        )


# ── 导入 / 验签 / 幂等 / 冲突 ───────────────────────────────────────────────


class TestImportPackage:
    def test_import_success_and_idempotent(self, session, units):
        _key(session, units.g1.id, now=datetime(2026, 1, 1, tzinfo=timezone.utc))
        raw = _make_raw(
            session, units.g1.id, now=datetime(2026, 12, 1, tzinfo=timezone.utc)
        )
        pkg, already = svc.import_package(session, raw, actor_id=7)
        assert already is False
        assert pkg.status == "received"
        assert pkg.received_by == 7
        assert pkg.sha256 == hashlib.sha256(raw).hexdigest()
        assert pkg.manifest_json
        assert Path(pkg.file_path).exists()
        assert Path(pkg.file_path).name == f"{pkg.package_id}.mrpack"
        again, already2 = svc.import_package(session, raw)
        assert already2 is True
        assert again.id == pkg.id

    def test_import_tamper_same_package_id(self, session, units):
        _key(session, units.g1.id, now=datetime(2026, 1, 1, tzinfo=timezone.utc))
        raw = _make_raw(
            session, units.g1.id, now=datetime(2026, 12, 1, tzinfo=timezone.utc)
        )
        svc.import_package(session, raw)
        tampered = _rewrite_manifest(raw, lambda m: m.update({"app_version": "2.0.0"}))
        err = _assert_error(lambda: svc.import_package(session, tampered), CODE_TAMPER)
        assert "篡改" in str(err)
        assert session.query(ReportPackage).count() == 1

    def test_import_signature_failed_verticals(self, session, units, monkeypatch):
        _key(session, units.g1.id, now=datetime(2026, 1, 1, tzinfo=timezone.utc))
        raw = _make_raw(
            session, units.g1.id, now=datetime(2026, 12, 1, tzinfo=timezone.utc)
        )
        monkeypatch.setattr(
            unit_key_service,
            "verify_package",
            lambda *a, **k: {"valid": False, "reason": "bad_signature"},
        )
        err = _assert_error(lambda: svc.import_package(session, raw), CODE_FORBIDDEN)
        assert "bad_signature" in str(err)
        monkeypatch.setattr(unit_key_service, "verify_package", lambda *a, **k: {"valid": False})
        err = _assert_error(lambda: svc.import_package(session, raw), CODE_FORBIDDEN)
        assert "bad_signature" in str(err)

    def test_import_signature_before_checksum_validation(self, session, units):
        _key(session, units.g1.id, now=datetime(2026, 1, 1, tzinfo=timezone.utc))
        raw = _make_raw(
            session, units.g1.id, now=datetime(2026, 12, 1, tzinfo=timezone.utc)
        )
        # 仅改 data 字节（manifest 签名仍有效）→ 先验签通过，再校验 checksum 失败
        members = _members(raw)
        members["data/form_form_a.jsonl"] = members["data/form_form_a.jsonl"] + b" "
        err = _assert_error(lambda: svc.import_package(session, _zip(members)), CODE_INVALID)
        assert "checksums" in str(err)
        # 改 manifest（签名失效）→ 即使 checksums 也未同步，仍先报验签失败
        members = _members(raw)
        manifest = json.loads(members["manifest.json"])
        manifest["app_version"] = "9.9.9"
        members["manifest.json"] = svc.canonical_json_bytes(manifest)
        err = _assert_error(lambda: svc.import_package(session, _zip(members)), CODE_FORBIDDEN)
        assert "签名校验失败" in str(err)

    def test_import_signature_time_must_match_signed_manifest(self, session, units):
        _key(session, units.g1.id, now=datetime(2026, 1, 1, tzinfo=timezone.utc))
        raw = _make_raw(
            session, units.g1.id, now=datetime(2026, 12, 1, tzinfo=timezone.utc)
        )
        # signed_at 不在签名覆盖范围内：改写它不能绕过密钥有效期判定
        shifted = _rewrite_signature(raw, signed_at="2026-12-02T00:00:00+00:00")
        err = _assert_error(lambda: svc.import_package(session, shifted), CODE_INVALID)
        assert "created_at" in str(err)
        malformed = _rewrite_signature(raw, signed_at="not-a-time")
        err = _assert_error(lambda: svc.import_package(session, malformed), CODE_INVALID)
        assert "签名时间" in str(err)
        assert session.query(ReportPackage).count() == 0

    def test_import_same_seq_conflict(self, session, units):
        _key(session, units.g1.id, now=datetime(2026, 1, 1, tzinfo=timezone.utc))
        raw1 = _make_raw(
            session, units.g1.id, seq=1, now=datetime(2026, 12, 1, tzinfo=timezone.utc)
        )
        raw2 = _make_raw(
            session, units.g1.id, seq=1, now=datetime(2026, 12, 2, tzinfo=timezone.utc)
        )
        svc.import_package(session, raw1)
        err = _assert_error(lambda: svc.import_package(session, raw2), CODE_CONFLICT)
        assert "seq" in str(err)

    def test_import_unit_missing_and_inactive(self, session, units):
        _key(session, units.g1.id, now=datetime(2026, 1, 1, tzinfo=timezone.utc))
        raw = _make_raw(
            session, units.g1.id, now=datetime(2026, 12, 1, tzinfo=timezone.utc)
        )
        mutated = _rewrite_manifest(raw, lambda m: m.update({"unit_code": "999999"}))
        _assert_error(lambda: svc.import_package(session, mutated), CODE_FORBIDDEN, "不存在")

        units.g1.status = "inactive"
        session.commit()
        _assert_error(lambda: svc.import_package(session, raw), CODE_FORBIDDEN, "停用")

    def test_import_key_missing_or_wrong_unit(self, session, units):
        key = _key(session, units.g1.id, now=datetime(2026, 1, 1, tzinfo=timezone.utc))
        raw = _make_raw(
            session, units.g1.id, now=datetime(2026, 12, 1, tzinfo=timezone.utc)
        )
        key.unit_id = units.g2.id
        session.commit()
        _assert_error(lambda: svc.import_package(session, raw), CODE_FORBIDDEN, "密钥")
        session.delete(key)
        session.commit()
        _assert_error(lambda: svc.import_package(session, raw), CODE_FORBIDDEN, "密钥")

    def test_import_grant_not_edit(self, session, units):
        _key(session, units.g1.id, now=datetime(2026, 1, 1, tzinfo=timezone.utc))
        raw = _make_raw(
            session, units.g1.id, now=datetime(2026, 12, 1, tzinfo=timezone.utc)
        )
        session.query(UnitGrant).filter(
            UnitGrant.unit_id == units.g1.id, UnitGrant.form_code == "form_a"
        ).update({"grant_level": "view"})
        session.commit()
        _assert_error(lambda: svc.import_package(session, raw), CODE_FORBIDDEN, "授权")

    def test_import_base_package_valid_and_invalid(self, session, units):
        _key(session, units.g1.id, now=datetime(2026, 1, 1, tzinfo=timezone.utc))
        now = datetime(2026, 12, 1, tzinfo=timezone.utc)
        raw1 = _make_raw(session, units.g1.id, seq=1, now=now)
        pkg1, _ = svc.import_package(session, raw1)
        raw2 = _make_raw(
            session,
            units.g1.id,
            seq=2,
            base_package_id=pkg1.package_id,
            form_data={"form_a": [{"n": 2}]},
            now=now,
        )
        pkg2, _ = svc.import_package(session, raw2)
        assert pkg2.base_package_id == pkg1.package_id

        # 基线不存在（导出后删除基线记录）
        raw3 = _make_raw(
            session,
            units.g1.id,
            seq=3,
            base_package_id=pkg1.package_id,
            form_data={"form_a": [{"n": 3}]},
            now=now,
        )
        base_row = session.query(ReportPackage).filter_by(package_id=pkg1.package_id).one()
        session.delete(base_row)
        session.commit()
        _assert_error(lambda: svc.import_package(session, raw3), CODE_INVALID, "基线")

        # 基线周期不匹配
        base2 = session.query(ReportPackage).filter_by(package_id=pkg2.package_id).one()
        raw4 = _make_raw(
            session,
            units.g1.id,
            seq=4,
            base_package_id=pkg2.package_id,
            form_data={"form_a": [{"n": 4}]},
            now=now,
        )
        base2.period = "2026-11"
        session.commit()
        _assert_error(lambda: svc.import_package(session, raw4), CODE_INVALID, "基线")
        # 恢复周期，改用「基线序号不小于当前」分支
        base2.period = "2026-12"
        base2.seq = 99
        session.commit()
        _assert_error(lambda: svc.import_package(session, raw4), CODE_INVALID, "序号")

    def test_import_output_dir_and_write_failures(self, session, units, monkeypatch, tmp_path):
        _key(session, units.g1.id, now=datetime(2026, 1, 1, tzinfo=timezone.utc))
        raw = _make_raw(
            session, units.g1.id, now=datetime(2026, 12, 1, tzinfo=timezone.utc)
        )
        blocker = tmp_path / "blocked"
        blocker.write_text("file", encoding="utf-8")
        monkeypatch.setattr(svc, "get_runtime_exports_path", lambda sub="": blocker)
        _assert_error(lambda: svc.import_package(session, raw), CODE_STATE, "输出目录")
        assert session.query(ReportPackage).count() == 0

        out_dir = tmp_path / "exists"
        out_dir.mkdir()
        manifest = json.loads(_members(raw)["manifest.json"])
        (out_dir / f"{manifest['package_id']}.mrpack").mkdir()
        monkeypatch.setattr(svc, "get_runtime_exports_path", lambda sub="": out_dir)
        _assert_error(lambda: svc.import_package(session, raw), CODE_STATE, "落盘失败")
        assert session.query(ReportPackage).count() == 0

    def test_import_commit_failure_propagates(self, session, units, monkeypatch):
        _key(session, units.g1.id, now=datetime(2026, 1, 1, tzinfo=timezone.utc))
        raw = _make_raw(
            session, units.g1.id, now=datetime(2026, 12, 1, tzinfo=timezone.utc)
        )

        def _boom(db, path, msg):
            raise svc.ReportPackageError(msg, CODE_CONFLICT)

        monkeypatch.setattr(svc, "_commit_or_cleanup", _boom)
        _assert_error(lambda: svc.import_package(session, raw), CODE_CONFLICT)


# ── 校验 / 提交 / 撤回状态机 ────────────────────────────────────────────────


class TestStateMachine:
    def test_get_or_raise_variants(self, session, units):
        pkg = _import(session, units)
        assert svc._get_or_raise(session, pkg.package_id).id == pkg.id
        assert svc._get_or_raise(session, str(pkg.id)).id == pkg.id
        _assert_error(lambda: svc._get_or_raise(session, "999999"), CODE_NOT_FOUND)
        _assert_error(lambda: svc._get_or_raise(session, "no-such"), CODE_NOT_FOUND)

    def test_validate_success_idempotent_and_state_error(self, session, units):
        pkg = _import(session, units)
        validated = svc.validate_package(session, pkg.package_id, actor_id=1)
        assert validated.status == "validated"
        assert validated.validated_at is not None
        assert validated.error_summary is None
        assert svc.validate_package(session, pkg.package_id).status == "validated"

        svc.commit_package(session, pkg.package_id)
        _assert_error(lambda: svc.validate_package(session, pkg.package_id), CODE_STATE)
        _assert_error(lambda: svc.validate_package(session, "missing"), CODE_NOT_FOUND)

    def test_validate_missing_and_oversize_files_mark_rejected(self, session, units, monkeypatch):
        pkg1 = _import(session, units, seq=1)
        Path(pkg1.file_path).unlink()
        _assert_error(lambda: svc.validate_package(session, pkg1.package_id), CODE_STATE, "不可读")
        session.refresh(pkg1)
        assert pkg1.status == "rejected"
        assert pkg1.error_summary == "落盘包文件不可读或已丢失"

        pkg2 = _import(session, units, seq=2)
        monkeypatch.setattr(svc, "MAX_PACKAGE_BYTES", 1)
        _assert_error(lambda: svc.validate_package(session, pkg2.package_id), CODE_TAMPER)
        session.refresh(pkg2)
        assert pkg2.status == "rejected"
        assert "不一致" in pkg2.error_summary

    def test_validate_tampered_content_and_structure_failure(self, session, units):
        pkg = _import(session, units, seq=1)
        Path(pkg.file_path).write_bytes(b"not zip")
        _assert_error(lambda: svc.validate_package(session, pkg.package_id), CODE_INVALID)
        session.refresh(pkg)
        assert pkg.status == "rejected"

        pkg2 = _import(session, units, seq=2)
        raw_other = _make_raw(session, units.g1.id, seq=3, now=datetime(2026, 12, 1, tzinfo=timezone.utc))
        Path(pkg2.file_path).write_bytes(raw_other)
        _assert_error(lambda: svc.validate_package(session, pkg2.package_id), CODE_TAMPER)
        session.refresh(pkg2)
        assert pkg2.status == "rejected"

        # 同 sha 但 manifest package_id 与记录不一致（覆盖第二个比较条件）
        pkg3 = _import(session, units, seq=4)
        raw3 = Path(pkg3.file_path).read_bytes()
        other_raw = _make_raw(session, units.g1.id, seq=5, now=datetime(2026, 12, 1, tzinfo=timezone.utc))
        pkg3.sha256 = hashlib.sha256(other_raw).hexdigest()
        session.commit()
        assert raw3 != other_raw
        Path(pkg3.file_path).write_bytes(other_raw)
        _assert_error(lambda: svc.validate_package(session, pkg3.package_id), CODE_TAMPER)
        session.refresh(pkg3)
        assert pkg3.status == "rejected"

    def test_validate_verify_and_payload_failures_mark_rejected(self, session, units, monkeypatch):
        pkg = _import(session, units, seq=1)
        pkg2 = _import(session, units, seq=2)
        session.query(UnitGrant).filter(
            UnitGrant.unit_id == units.g1.id, UnitGrant.form_code == "form_a"
        ).update({"grant_level": "view"})
        session.commit()
        _assert_error(lambda: svc.validate_package(session, pkg.package_id), CODE_FORBIDDEN)
        session.refresh(pkg)
        assert pkg.status == "rejected"

        session.query(UnitGrant).filter(
            UnitGrant.unit_id == units.g1.id, UnitGrant.form_code == "form_a"
        ).update({"grant_level": "edit"})
        session.commit()
        monkeypatch.setattr(
            svc,
            "_validate_package_payload",
            MagicMock(side_effect=svc.ReportPackageError("内容损坏", CODE_INVALID)),
        )
        _assert_error(lambda: svc.validate_package(session, pkg2.package_id), CODE_INVALID)
        session.refresh(pkg2)
        assert pkg2.status == "rejected"
        assert pkg2.error_summary == "内容损坏"

    def test_commit_lifecycle_supersede_and_late_archive(self, session, units):
        pkg1 = _import(session, units, seq=1)
        _assert_error(lambda: svc.commit_package(session, pkg1.package_id), CODE_STATE)
        svc.validate_package(session, pkg1.package_id)
        c1 = svc.commit_package(session, pkg1.package_id, actor_id=3)
        assert c1.status == "committed"
        assert c1.committed_by == 3
        assert c1.committed_at is not None
        assert svc.commit_package(session, pkg1.package_id).status == "committed"
        r1 = session.query(ReportReceipt).filter_by(package_id=pkg1.package_id).one()
        assert r1.result == "accepted"

        pkg2 = _import(session, units, seq=2)
        svc.validate_package(session, pkg2.package_id)
        svc.commit_package(session, pkg2.package_id)
        session.refresh(pkg1)
        assert pkg1.status == "superseded"
        r2 = session.query(ReportReceipt).filter_by(package_id=pkg2.package_id).one()
        assert r2.result == "accepted"

        # 真实迟到：seq2 先提交，之后 seq1 才提交 → 仅归档
        pkg_old = _import(session, units, seq=1, period="2026-11")
        # 同周期建立 seq2 并先提交
        pkg_high = _import(session, units, seq=2, period="2026-11")
        svc.validate_package(session, pkg_high.package_id)
        svc.commit_package(session, pkg_high.package_id)
        svc.validate_package(session, pkg_old.package_id)
        archived = svc.commit_package(session, pkg_old.package_id)
        assert archived.status == "archived"
        assert svc.commit_package(session, pkg_old.package_id).status == "archived"
        r_late = session.query(ReportReceipt).filter_by(package_id=pkg_old.package_id).one()
        assert r_late.result == "archived"

    def test_commit_supersedes_all_old_committed_rows(self, session, units):
        pkg = _import(session, units, seq=5, period="2026-10")
        for seq in (1, 2):
            session.add(
                ReportPackage(
                    package_id=str(uuid.uuid4()),
                    unit_id=units.g1.id,
                    unit_code="100001",
                    period="2026-10",
                    seq=seq,
                    file_path="x",
                    file_size=1,
                    sha256="a" * 64,
                    signature="s",
                    signer_key_id="k",
                    record_count=0,
                    manifest_json="{}",
                    status="committed",
                )
            )
        session.commit()
        svc.validate_package(session, pkg.package_id)
        svc.commit_package(session, pkg.package_id)
        rows = session.query(ReportPackage).filter_by(period="2026-10", status="superseded").all()
        assert len(rows) == 2

    def test_revoke_restores_latest_and_handles_missing(self, session, units):
        _assert_error(lambda: svc.revoke_package(session, "missing"), CODE_NOT_FOUND)
        pkgs = []
        for seq in (1, 2, 3):
            pkg = _import(session, units, seq=seq, form_data={"form_a": [{"n": seq}]})
            svc.validate_package(session, pkg.package_id)
            svc.commit_package(session, pkg.package_id)
            pkgs.append(pkg)
        _assert_error(lambda: svc.revoke_package(session, pkgs[0].package_id), CODE_STATE)
        session.refresh(pkgs[1])
        session.refresh(pkgs[2])
        assert pkgs[1].status == "superseded"
        assert pkgs[2].status == "committed"
        revoked = svc.revoke_package(session, pkgs[2].package_id, actor_id=5)
        assert revoked.status == "revoked"
        assert revoked.revoked_by == 5
        assert revoked.revoked_at is not None
        session.refresh(pkgs[1])
        assert pkgs[1].status == "committed"
        session.refresh(pkgs[0])
        assert pkgs[0].status == "superseded"
        r2 = session.query(ReportReceipt).filter_by(package_id=pkgs[2].package_id).one()
        assert r2.result == "revoked"

        # 撤回 seq2 后恢复到 seq1（superseded → committed）
        svc.revoke_package(session, pkgs[1].package_id)
        session.refresh(pkgs[1])
        session.refresh(pkgs[0])
        assert pkgs[1].status == "revoked"
        assert pkgs[0].status == "committed"
        # 撤回无上一版本的当前版本：previous 为 None 分支
        svc.revoke_package(session, pkgs[0].package_id)
        session.refresh(pkgs[0])
        assert pkgs[0].status == "revoked"


class TestListAndReceipts:
    def test_list_filters(self, session, units):
        _key(session, units.g1.id, now=datetime(2026, 1, 1, tzinfo=timezone.utc))
        p1, _ = _export_raw(
            session, units.g1.id, seq=1, period="2026-11",
            now=datetime(2026, 12, 1, tzinfo=timezone.utc),
        )
        p2, _ = _export_raw(
            session, units.g1.id, seq=2, period="2026-12",
            now=datetime(2026, 12, 2, tzinfo=timezone.utc),
        )
        assert len(svc.list_packages(session)) == 2
        assert len(svc.list_packages(session, unit_id=units.g1.id)) == 2
        assert len(svc.list_packages(session, unit_code="100001")) == 2
        assert len(svc.list_packages(session, status="received")) == 2
        assert [p.package_id for p in svc.list_packages(session, period="2026-12")] == [
            p2.package_id
        ]
        assert svc.list_packages(session, status="committed") == []
        assert svc.list_packages(session, unit_id=units.g2.id) == []
        assert p1.package_id != p2.package_id

# ── 基层导出 ────────────────────────────────────────────────────────────────


class TestExportUnitPackage:
    def test_export_success_and_manifest_parseable(self, session, units):
        key = _key(session, units.g1.id, now=datetime(2026, 11, 1, tzinfo=timezone.utc))
        pkg, raw = _export_raw(
            session,
            units.g1.id,
            seq=2,
            period="2026",
            form_data={"form_b": [{"x": 1}], "form_a": [{"n": 1}]},
            now=datetime(2026, 12, 1, 8, 0, tzinfo=timezone(timedelta(hours=8))),
        )
        assert pkg.status == "received"
        assert pkg.signer_key_id == key.key_id
        assert Path(pkg.file_path).exists()
        parsed = svc.parse_package(raw)
        assert parsed["manifest"]["form_keys"] == ["form_a", "form_b"]
        assert parsed["manifest"]["created_at"].startswith("2026-12-01T00:00:00")
        assert parsed["manifest"]["record_count"] == 2
        assert parsed["signature"]["key_id"] == key.key_id

    def test_export_naive_now_and_default_now(self, session, units):
        _key(session, units.g1.id, now=datetime(2026, 1, 1, tzinfo=timezone.utc))
        pkg, _ = _export_raw(
            session,
            units.g1.id,
            seq=1,
            now=datetime(2026, 12, 1, 0, 0),
            form_data={"form_a": []},
        )
        assert pkg.period == "2026-12"
        _export_raw(session, units.g1.id, seq=2, form_data={"form_a": [{"n": 2}]})

    def test_export_unit_errors(self, session, units):
        _assert_error(
            lambda: svc.export_unit_package(
                session,
                unit_id=99999,
                period="2026-12",
                seq=1,
                form_data={"form_a": []},
                app_version="1.0.0",
            ),
            CODE_NOT_FOUND,
        )
        _assert_error(
            lambda: svc.export_unit_package(
                session,
                unit_id=units.g3.id,
                period="2026-12",
                seq=1,
                form_data={"form_a": []},
                app_version="1.0.0",
            ),
            CODE_FORBIDDEN,
        )
        bad_code = Unit(unit_code="BAD", name="编码非法", unit_type="grassroots")
        bad_name = Unit(unit_code="100009", name="   ", unit_type="grassroots")
        session.add_all([bad_code, bad_name])
        session.commit()
        _assert_error(
            lambda: svc.export_unit_package(
                session,
                unit_id=bad_code.id,
                period="2026-12",
                seq=1,
                form_data={"form_a": []},
                app_version="1.0.0",
            ),
            CODE_INVALID,
            "单位编码",
        )
        _assert_error(
            lambda: svc.export_unit_package(
                session,
                unit_id=bad_name.id,
                period="2026-12",
                seq=1,
                form_data={"form_a": []},
                app_version="1.0.0",
            ),
            CODE_INVALID,
            "单位名称",
        )
        _assert_error(
            lambda: svc.export_unit_package(
                session,
                unit_id=units.g1.id,
                period="2026-12",
                seq=1,
                form_data={"form_a": []},
                app_version=" ",
            ),
            CODE_INVALID,
        )
        _assert_error(
            lambda: svc.export_unit_package(
                session,
                unit_id=units.g1.id,
                period="2026-12",
                seq=1,
                form_data={"form_a": []},
                app_version=123,  # type: ignore[arg-type]
            ),
            CODE_INVALID,
        )

    def test_export_input_errors(self, session, units):
        _key(session, units.g1.id, now=datetime(2026, 1, 1, tzinfo=timezone.utc))
        base = dict(unit_id=units.g1.id, period="2026-12", seq=1, app_version="1.0.0")
        _assert_error(
            lambda: svc.export_unit_package(session, **{**base, "period": "bad"}, form_data={"form_a": []}),
            CODE_INVALID,
        )
        _assert_error(
            lambda: svc.export_unit_package(session, **{**base, "period": None}, form_data={"form_a": []}),
            CODE_INVALID,
        )
        _assert_error(
            lambda: svc.export_unit_package(session, **{**base, "seq": True}, form_data={"form_a": []}),
            CODE_INVALID,
        )
        _assert_error(
            lambda: svc.export_unit_package(session, **{**base, "seq": 0}, form_data={"form_a": []}),
            CODE_INVALID,
        )
        _assert_error(
            lambda: svc.export_unit_package(session, **{**base, "seq": "1"}, form_data={"form_a": []}),
            CODE_INVALID,
        )
        _assert_error(
            lambda: svc.export_unit_package(session, **base, form_data=None),
            CODE_INVALID,
        )
        _assert_error(
            lambda: svc.export_unit_package(session, **base, form_data={}),
            CODE_INVALID,
        )
        _assert_error(
            lambda: svc.export_unit_package(session, **base, form_data={"bad-key": []}),
            CODE_INVALID,
        )
        _assert_error(
            lambda: svc.export_unit_package(session, **base, form_data={1: []}),  # type: ignore[dict-item]
            CODE_INVALID,
        )
        _assert_error(
            lambda: svc.export_unit_package(session, **base, form_data={"form_a": []}, base_package_id="  "),
            CODE_INVALID,
        )
        _assert_error(
            lambda: svc.export_unit_package(session, **base, form_data={"form_a": []}, base_package_id=123),
            CODE_INVALID,
        )
        _assert_error(
            lambda: svc.export_unit_package(session, **base, form_data={"form_view": []}),
            CODE_FORBIDDEN,
        )
        _assert_error(
            lambda: svc.export_unit_package(session, **base, form_data={"form_a": "not-list"}),
            CODE_INVALID,
        )
        _assert_error(
            lambda: svc.export_unit_package(session, **base, form_data={"form_a": [1]}),
            CODE_INVALID,
        )
        svc.export_unit_package(session, **base, form_data={"form_a": []})
        _assert_error(
            lambda: svc.export_unit_package(session, **base, form_data={"form_a": []}),
            CODE_CONFLICT,
        )

    def test_export_base_invalid_and_valid(self, session, units):
        _key(session, units.g1.id, now=datetime(2026, 1, 1, tzinfo=timezone.utc))
        _key(session, units.g2.id, now=datetime(2026, 1, 1, tzinfo=timezone.utc))
        base = svc.export_unit_package(
            session,
            unit_id=units.g1.id,
            period="2026-12",
            seq=1,
            form_data={"form_a": [{"n": 1}]},
            app_version="1.0.0",
        )
        pkg = svc.export_unit_package(
            session,
            unit_id=units.g1.id,
            period="2026-12",
            seq=2,
            form_data={"form_a": [{"n": 2}]},
            base_package_id=base.package_id,
            app_version="1.0.0",
        )
        assert pkg.base_package_id == base.package_id
        _assert_error(
            lambda: svc.export_unit_package(
                session,
                unit_id=units.g1.id,
                period="2026-12",
                seq=3,
                form_data={"form_a": []},
                base_package_id="missing",
                app_version="1.0.0",
            ),
            CODE_INVALID,
            "基线",
        )
        other = svc.export_unit_package(
            session,
            unit_id=units.g2.id,
            period="2026-12",
            seq=1,
            form_data={"form_a": []},
            app_version="1.0.0",
        )
        _assert_error(
            lambda: svc.export_unit_package(
                session,
                unit_id=units.g1.id,
                period="2026-12",
                seq=3,
                form_data={"form_a": []},
                base_package_id=other.package_id,
                app_version="1.0.0",
            ),
            CODE_INVALID,
            "基线",
        )
        prev_period = svc.export_unit_package(
            session,
            unit_id=units.g1.id,
            period="2026-11",
            seq=1,
            form_data={"form_a": []},
            app_version="1.0.0",
        )
        _assert_error(
            lambda: svc.export_unit_package(
                session,
                unit_id=units.g1.id,
                period="2026-12",
                seq=3,
                form_data={"form_a": []},
                base_package_id=prev_period.package_id,
                app_version="1.0.0",
            ),
            CODE_INVALID,
            "基线",
        )
        later_base = svc.export_unit_package(
            session,
            unit_id=units.g1.id,
            period="2026-10",
            seq=5,
            form_data={"form_a": []},
            app_version="1.0.0",
        )
        _assert_error(
            lambda: svc.export_unit_package(
                session,
                unit_id=units.g1.id,
                period="2026-10",
                seq=2,
                form_data={"form_a": []},
                base_package_id=later_base.package_id,
                app_version="1.0.0",
            ),
            CODE_INVALID,
            "基线",
        )

    def test_export_key_errors(self, session, units, monkeypatch):
        _assert_error(
            lambda: svc.export_unit_package(
                session,
                unit_id=units.g1.id,
                period="2026-12",
                seq=1,
                form_data={"form_a": []},
                app_version="1.0.0",
            ),
            CODE_KEY,
        )
        _key(
            session,
            units.g1.id,
            valid_days=1,
            now=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
        _assert_error(
            lambda: svc.export_unit_package(
                session,
                unit_id=units.g1.id,
                period="2026-12",
                seq=1,
                form_data={"form_a": []},
                app_version="1.0.0",
                now=datetime(2027, 1, 1, tzinfo=timezone.utc),
            ),
            CODE_KEY,
        )
        monkeypatch.setattr(
            unit_key_service,
            "get_active_key",
            MagicMock(side_effect=unit_key_service.UnitKeyError("boom")),
        )
        _assert_error(
            lambda: svc.export_unit_package(
                session,
                unit_id=units.g1.id,
                period="2026-12",
                seq=1,
                form_data={"form_a": []},
                app_version="1.0.0",
                now=datetime(2026, 1, 1, 1, tzinfo=timezone.utc),
            ),
            CODE_KEY,
            "读取签名密钥失败",
        )

    def test_export_sign_error(self, session, units, monkeypatch):
        _key(session, units.g1.id, now=datetime(2026, 1, 1, tzinfo=timezone.utc))
        monkeypatch.setattr(
            unit_key_service,
            "sign_package",
            MagicMock(side_effect=unit_key_service.UnitKeyError("sign boom")),
        )
        _assert_error(
            lambda: svc.export_unit_package(
                session,
                unit_id=units.g1.id,
                period="2026-12",
                seq=1,
                form_data={"form_a": []},
                app_version="1.0.0",
                now=datetime(2026, 12, 1, tzinfo=timezone.utc),
            ),
            CODE_KEY,
            "签名失败",
        )

    def test_export_serialization_and_size_limits(self, session, units, monkeypatch):
        _key(session, units.g1.id, now=datetime(2026, 1, 1, tzinfo=timezone.utc))
        for bad in ({1, 2}, float("nan")):
            _assert_error(
                lambda bad=bad: svc.export_unit_package(
                    session,
                    unit_id=units.g1.id,
                    period="2026-12",
                    seq=1,
                    form_data={"form_a": [{"bad": bad}]},
                    app_version="1.0.0",
                    now=datetime(2026, 12, 1, tzinfo=timezone.utc),
                ),
                CODE_INVALID,
                "序列化",
            )
        monkeypatch.setattr(svc, "MAX_UNCOMPRESSED_BYTES", 1)
        _assert_error(
            lambda: svc.export_unit_package(
                session,
                unit_id=units.g1.id,
                period="2026-12",
                seq=1,
                form_data={"form_a": [{"n": 1}]},
                app_version="1.0.0",
                now=datetime(2026, 12, 1, tzinfo=timezone.utc),
            ),
            CODE_INVALID,
            "解压后大小",
        )
        monkeypatch.setattr(svc, "MAX_UNCOMPRESSED_BYTES", 256 * 1024 * 1024)
        monkeypatch.setattr(svc, "MAX_PACKAGE_BYTES", 1)
        _assert_error(
            lambda: svc.export_unit_package(
                session,
                unit_id=units.g1.id,
                period="2026-12",
                seq=1,
                form_data={"form_a": [{"n": 1}]},
                app_version="1.0.0",
                now=datetime(2026, 12, 1, tzinfo=timezone.utc),
            ),
            CODE_INVALID,
            "超过大小上限",
        )

    def test_export_output_dir_and_write_failures(self, session, units, monkeypatch, tmp_path):
        _key(session, units.g1.id, now=datetime(2026, 1, 1, tzinfo=timezone.utc))
        blocker = tmp_path / "blocked"
        blocker.write_text("x", encoding="utf-8")
        monkeypatch.setattr(svc, "get_runtime_exports_path", lambda sub="": blocker)
        _assert_error(
            lambda: svc.export_unit_package(
                session,
                unit_id=units.g1.id,
                period="2026-12",
                seq=1,
                form_data={"form_a": []},
                app_version="1.0.0",
                now=datetime(2026, 12, 1, tzinfo=timezone.utc),
            ),
            CODE_STATE,
            "输出目录",
        )
        assert session.query(ReportPackage).count() == 0

        monkeypatch.setattr(svc, "get_runtime_exports_path", lambda sub="": tmp_path / "out")
        monkeypatch.setattr(
            svc,
            "_write_package_file",
            MagicMock(side_effect=svc.ReportPackageError("落盘失败", CODE_STATE)),
        )
        _assert_error(
            lambda: svc.export_unit_package(
                session,
                unit_id=units.g1.id,
                period="2026-12",
                seq=1,
                form_data={"form_a": []},
                app_version="1.0.0",
                now=datetime(2026, 12, 1, tzinfo=timezone.utc),
            ),
            CODE_STATE,
            "落盘失败",
        )
